"""Small synchronous UCI process wrapper, portable across Windows and Linux.

A persistent engine instance is kept open for the duration of the application so
that each move does not pay the cost of spawning a new process and running the UCI
handshake.  ``PersistentUciEngine`` wraps a background thread that owns the engine
and executes requests sequentially.  ``LocalUciEngine`` is kept for one-shot
verification calls (e.g. ``refresh_engine_status``).
"""

from __future__ import annotations

import queue
import subprocess
import threading
from pathlib import Path

import chess


class LocalUciEngine:
    def __init__(self, path: str | Path, timeout: float = 15.0):
        self.path = str(path)
        self.timeout = timeout
        self.process: subprocess.Popen[str] | None = None
        self.lines: queue.Queue[str | None] = queue.Queue()
        self.name = Path(path).name

    def __enter__(self):
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.process = subprocess.Popen(
            [self.path],
            cwd=str(Path(self.path).resolve().parent),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creation_flags,
        )
        try:
            threading.Thread(target=self._read_output, daemon=True).start()
            self._send("uci")
            while True:
                line = self._next_line()
                if line.startswith("id name "):
                    self.name = line[8:].strip()
                if line == "uciok":
                    break
            self.ping()
            return self
        except BaseException:
            self._stop_process()
            raise

    def __exit__(self, _exc_type, _exc, _tb):
        self._stop_process()

    def _stop_process(self) -> None:
        process = self.process
        if process is None:
            return
        try:
            if process.poll() is None:
                if process.stdin:
                    try:
                        process.stdin.write("quit\n")
                        process.stdin.flush()
                    except OSError:
                        pass
                process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                process.terminate()
            except OSError:
                pass
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        finally:
            for stream in (process.stdin, process.stdout):
                if stream:
                    try:
                        stream.close()
                    except OSError:
                        pass
            self.process = None

    def _read_output(self) -> None:
        process = self.process
        if process is None or process.stdout is None:
            return
        try:
            for line in process.stdout:
                self.lines.put(line.rstrip("\r\n"))
        except (OSError, ValueError):
            pass
        finally:
            self.lines.put(None)

    def _send(self, command: str) -> None:
        if not self.process or not self.process.stdin or self.process.poll() is not None:
            raise RuntimeError("Stockfish is not running.")
        self.process.stdin.write(command + "\n")
        self.process.stdin.flush()

    def _next_line(self) -> str:
        try:
            line = self.lines.get(timeout=self.timeout)
        except queue.Empty as exc:
            raise TimeoutError(f"Stockfish did not answer within {self.timeout:g} seconds.") from exc
        if line is None:
            code = self.process.poll() if self.process else None
            raise RuntimeError(f"Stockfish closed its output (exit code {code}).")
        return line

    def ping(self) -> None:
        self._send("isready")
        while self._next_line() != "readyok":
            pass

    def validate_move(self, board: chess.Board, move_uci: str) -> tuple[bool, str]:
        """Ask Stockfish to load a candidate move in the supplied position."""
        move = chess.Move.from_uci(move_uci)
        self._send(f"position fen {board.fen()} moves {move_uci}")
        self._send("isready")
        try:
            while True:
                line = self._next_line()
                if "CRITICAL ERROR" in line:
                    return False, line.split("Reason:", 1)[-1].strip()
                if line == "readyok":
                    break
        except RuntimeError as exc:
            raise RuntimeError(f"Stockfish validation failed: {exc}") from exc

        # Older Stockfish builds may ignore an invalid move in the UCI position
        # command instead of reporting it. Keep the board state protected then.
        if move not in board.legal_moves:
            return False, f"Illegal move: {move_uci}"
        return True, "Move accepted"

    def set_skill_level(self, level: int) -> None:
        level = max(0, min(20, int(level)))
        self._send("setoption name Skill Level value " + str(level))
        self.ping()

    def best_move(self, board: chess.Board, move_time_ms: int = 700) -> chess.Move:
        if board.is_game_over():
            raise RuntimeError("The game is already over.")
        self._send("ucinewgame")
        self._send("position fen " + board.fen())
        self._send(f"go movetime {max(50, int(move_time_ms))}")
        while True:
            line = self._next_line()
            if line.startswith("bestmove "):
                token = line.split()[1]
                if token == "(none)" or token == "0000":
                    raise RuntimeError("Stockfish did not find a move in this position.")
                move = chess.Move.from_uci(token)
                if move not in board.legal_moves:
                    raise RuntimeError(f"Stockfish returned an illegal move: {token}")
                return move


# ---------------------------------------------------------------------------
# Persistent engine — stays open for the lifetime of the application
# ---------------------------------------------------------------------------

class _EngineRequest:
    """Work item placed on the persistent engine's request queue."""

    def __init__(self, board: chess.Board, level: int, move_time_ms: int):
        self.board = board
        self.level = level
        self.move_time_ms = move_time_ms
        self.result: chess.Move | None = None
        self.error: str | None = None
        self.evaluation: str = "—"
        self._done = threading.Event()

    def wait(self) -> tuple[chess.Move | None, str | None]:
        self._done.wait()
        return self.result, self.error

    def resolve(self, move: chess.Move | None, error: str | None) -> None:
        self.result = move
        self.error = error
        self._done.set()


class PersistentUciEngine:
    """A single Stockfish process kept alive between moves.

    Calls are non-blocking: ``request_move`` submits work to a background thread
    and immediately returns a request object.  Call ``request.wait()`` (or let the
    caller poll ``request._done``) to retrieve the result.

    Thread safety: only one move is computed at a time.  The background thread
    drains the queue sequentially.
    """

    def __init__(self, path: str | Path, timeout: float = 30.0):
        self.path = str(path)
        self.timeout = timeout
        self.name: str = Path(path).name
        self._queue: queue.Queue[_EngineRequest | None] = queue.Queue()
        self._failed = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="ChessArm-stockfish")
        self._thread.start()

    @property
    def healthy(self) -> bool:
        """Whether the worker can accept another Stockfish request."""
        return self._thread.is_alive() and not self._failed.is_set()

    def _fail_pending(self, message: str) -> None:
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                return
            if item is not None:
                item.resolve(None, message)

    def _run(self) -> None:
        """Engine thread: open Stockfish once, serve requests until shutdown."""
        try:
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            process = subprocess.Popen(
                [self.path],
                cwd=str(Path(self.path).resolve().parent),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creation_flags,
            )
        except OSError as exc:
            # Drain all pending requests with the startup error.
            err = f"OSError: {exc}"
            self._failed.set()
            self._fail_pending(err)
            return

        lines: queue.Queue[str | None] = queue.Queue()

        def _read() -> None:
            try:
                assert process.stdout is not None
                for line in process.stdout:
                    lines.put(line.rstrip("\r\n"))
            except (OSError, ValueError):
                pass
            finally:
                lines.put(None)

        threading.Thread(target=_read, daemon=True).start()

        def _send(cmd: str) -> None:
            assert process.stdin is not None
            process.stdin.write(cmd + "\n")
            process.stdin.flush()

        def _next(timeout: float = self.timeout) -> str:
            try:
                val = lines.get(timeout=timeout)
            except queue.Empty as exc:
                raise TimeoutError("Stockfish timed out.") from exc
            if val is None:
                raise RuntimeError(f"Stockfish closed its output (exit {process.poll()}).")
            return val

        try:
            _send("uci")
            while True:
                line = _next()
                if line.startswith("id name "):
                    self.name = line[8:].strip()
                if line == "uciok":
                    break
            _send("isready")
            while _next() != "readyok":
                pass

            current_level: int | None = None

            while True:
                request = self._queue.get()
                if request is None:
                    break  # Shutdown signal

                try:
                    if request.level != current_level:
                        level = max(0, min(20, request.level))
                        _send(f"setoption name Skill Level value {level}")
                        _send("isready")
                        while _next() != "readyok":
                            pass
                        current_level = level

                    _send("ucinewgame")
                    _send("position fen " + request.board.fen())
                    _send(f"go movetime {max(50, request.move_time_ms)}")

                    move: chess.Move | None = None
                    evaluation = "—"
                    while True:
                        line = _next(timeout=self.timeout)
                        if line.startswith("info ") and " score " in f" {line} ":
                            parts = line.split()
                            if "score" in parts:
                                index = parts.index("score")
                                if index + 2 < len(parts):
                                    kind, value = parts[index + 1], parts[index + 2]
                                    if kind == "cp":
                                        try:
                                            evaluation = f"{int(value) / 100:+.2f}"
                                        except ValueError:
                                            evaluation = value
                                    elif kind == "mate":
                                        evaluation = f"mate {value}"
                        if line.startswith("bestmove "):
                            token = line.split()[1]
                            if token not in ("(none)", "0000"):
                                candidate = chess.Move.from_uci(token)
                                if candidate in request.board.legal_moves:
                                    move = candidate
                            break
                    request.evaluation = evaluation
                    if move is None:
                        request.resolve(None, "Stockfish did not find a legal move.")
                    else:
                        request.resolve(move, None)
                except Exception as exc:
                    request.resolve(None, f"{type(exc).__name__}: {exc}")
                    # A protocol or process error leaves the UCI stream state
                    # unknown. Stop this worker so the next move starts fresh.
                    self._failed.set()
                    break
        except Exception as exc:
            self._failed.set()
            self._fail_pending(f"{type(exc).__name__}: {exc}")
        finally:
            self._failed.set()
            self._fail_pending("Stockfish worker stopped before handling this request.")
            try:
                if process.poll() is None:
                    if process.stdin:
                        try:
                            process.stdin.write("quit\n")
                            process.stdin.flush()
                        except OSError:
                            pass
                    process.wait(timeout=2)
            except Exception:
                try:
                    process.kill()
                    process.wait()
                except Exception:
                    pass

    def request_move(self, board: chess.Board, level: int, move_time_ms: int) -> _EngineRequest:
        """Submit a move request.  Returns immediately; call ``.wait()`` for the result."""
        request = _EngineRequest(board.copy(stack=False), level, move_time_ms)
        if not self.healthy:
            request.resolve(None, "Stockfish worker is not running; it will be restarted for the next move.")
            return request
        self._queue.put(request)
        return request

    def shutdown(self) -> None:
        """Signal the engine thread to exit cleanly."""
        self._queue.put(None)
