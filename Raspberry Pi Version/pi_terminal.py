"""Complete headless Chess Arm controller for Raspberry Pi."""

from __future__ import annotations

import json
import os
import platform
import queue
import re
import select
import shutil
import signal
import sys
import threading
import time
from pathlib import Path

import chess
import cv2
import numpy as np

from arm_control import ArmHardware, load_arm_config, serial_ports
from engine_uci import PersistentUciEngine
from vision.board_geometry import (
    orient_camera_frame,
    orientation_text,
    square_name_from_image_cell,
    draw_board_overlay,
)
from vision.detector import OccupancyDetector, VisionDecision, VisionMove, subscribe_vision_log, vision_log
from vision.vision_camera import (
    camera_snapshot,
    panel_button_events,
    panel_debug_events,
    request_camera_frame,
    set_panel_display,
    start_camera_reader,
    stop_camera_reader,
)


ROOT = Path(__file__).resolve().parent
VISION_CONFIG_PATH = ROOT / "config" / "vision.json"
ENGINE_CONFIG_PATH = ROOT / "config" / "engine.json"
LOG_DIR = ROOT / "logs"
MOVE_RE = re.compile(r"^([a-h][1-8])\s*-->\s*([a-h][1-8])$", re.IGNORECASE)
VISION_DEFAULTS = {
    "port": "COM11", "baud": "460800", "a1_corner": "أسفل يمين",
    "files_axis": "أفقي", "mirror": True, "flip": False,
    "rotate_ccw": 90, "verify_stockfish_moves": True,
    "show_grid": True, "debug_occupancy": False, "average_frames": 1,
    "calibration": {},
}


def load_vision_settings() -> dict:
    settings = dict(VISION_DEFAULTS)
    try:
        saved = json.loads(VISION_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
    if isinstance(saved, dict):
        settings.update(saved)
    if not isinstance(settings.get("calibration"), dict):
        settings["calibration"] = {}
    try:
        settings["rotate_ccw"] = int(settings["rotate_ccw"]) % 360
    except (TypeError, ValueError):
        settings["rotate_ccw"] = 90
    settings["baud"] = "460800"
    settings["average_frames"] = 1
    # Verification is a required part of every Stockfish arm move.
    settings["verify_stockfish_moves"] = True
    return settings


def stockfish_path() -> str | None:
    candidates: list[str] = []
    configured = os.getenv("STOCKFISH_PATH", "").strip()
    if configured:
        candidates.append(configured)
    try:
        saved = str(json.loads(ENGINE_CONFIG_PATH.read_text(encoding="utf-8")).get("path", ""))
    except (OSError, ValueError, TypeError):
        saved = ""
    if saved:
        candidates.append(saved)
    found = shutil.which("stockfish")
    if found:
        candidates.append(found)
    candidates.extend(("/usr/games/stockfish", "/usr/bin/stockfish"))
    # Use a bundled copy only when the Pi already has no system installation.
    if platform.machine().lower() in ("aarch64", "arm64"):
        candidates.append(str(ROOT / "engines" / "stockfish" / "linux-arm64" / "stockfish"))
    for candidate in candidates:
        path = Path(candidate)
        if path.is_file() and path.suffix.lower() != ".exe":
            return str(path)
    return None


class PiChessArm:
    def __init__(self) -> None:
        self.events: queue.SimpleQueue = queue.SimpleQueue()
        self.log_events: queue.SimpleQueue = queue.SimpleQueue()
        self.hardware = ArmHardware(self.events)
        self.arm_config = load_arm_config()
        self.arm_config["enabled"] = True
        self.vision_settings = load_vision_settings()
        self.vision_settings["show_grid"] = True
        self.vision_port = str(self.vision_settings.get("port", ""))
        self.vision_baud = 460800
        self.orientation = orientation_text(
            str(self.vision_settings["a1_corner"]), str(self.vision_settings["files_axis"]),
        )
        self.detector = OccupancyDetector({
            "orientation": self.orientation,
            "debug_occupancy": bool(self.vision_settings.get("debug_occupancy", False)),
            "average_frames": int(self.vision_settings.get("average_frames") or 1),
            "calibration": self.vision_settings.get("calibration", {}),
        })
        self.latest_grid: np.ndarray | None = None
        self.board = chess.Board()
        self.flipped = False
        self.skill = 10
        self.think_ms = 700
        self.evaluation = "—"
        engine_file = stockfish_path()
        self.engine = PersistentUciEngine(engine_file) if engine_file else None
        self.engine_name = Path(engine_file).name if engine_file else "missing"
        self.engine_thinking = False

        self.running = True
        self.game_generation = 0
        self.arm_connected = False
        self.arm_armed = False
        self.arm_connecting = False
        self.arm_enabling = False
        self.arm_busy = False
        self.arm_request_id = 0
        self.active_arm_request: int | None = None
        self.arm_move_kind: str | None = None
        self.arm_port = ""
        self.arm_retry_at = time.monotonic() + 6.0
        self.arm_enable_retry_at = 0.0
        self.camera_started_port = ""
        self.camera_ready = False
        self.vision_ready = False
        self.pending_vision: tuple[VisionDecision, np.ndarray, str] | None = None
        self.pending_vision_baseline: np.ndarray | None = None
        self.vision_feedback: tuple[str, str] | None = None
        self._panel_blink_visible = True
        self._panel_blink_at = 0.0
        self.pending_stockfish_move: chess.Move | None = None
        self.pending_stockfish_position: chess.Board | None = None
        self.pending_stockfish_expected_sides: dict[str, tuple[str | None, str | None]] | None = None
        self.stockfish_stage: str | None = None
        self.pending_action: str | None = None
        self.capture_busy = False
        self.capture_cancel = threading.Event()
        self.latest_frame_path = LOG_DIR / "latest-frame.jpg"
        self.capture_index = 0
        self.last_camera_status = "camera starting"
        subscribe_vision_log(self._on_vision_log)

    def _on_vision_log(self, line: str) -> None:
        self.log_events.put(("Vision", str(line)))

    def _print(self, source: str, message: str) -> None:
        print(f"[{source}] {message}", flush=True)
        self._refresh_panel_display(message)

    def _refresh_panel_display(self, hint: str | None = None) -> None:
        lowered = (hint or "").lower()
        if self.pending_stockfish_move is not None and self.arm_busy:
            move = self.pending_stockfish_move
            lines = (f"BLACK {chess.square_name(move.from_square)}-->{chess.square_name(move.to_square)}", "ARM MOVING")
        elif self.vision_feedback is not None:
            lines = self.vision_feedback
            if lines[1] == "Illegal move  X" and not self._panel_blink_visible:
                lines = (lines[0], "Illegal move   ")
        elif "checking esp32" in lowered or "usb connection" in lowered:
            lines = ("CHECKING ESP32", "USB CONNECTION")
        elif "esp32" in lowered and "camera" in lowered and "ready" not in lowered:
            lines = ("ESP32 CONNECTED", "CHECKING CAMERA")
        elif "camera not ready" in lowered or "لم يرد على ping" in lowered or "لم تؤكد جاهزيتها" in lowered:
            lines = ("CAMERA NOT READY", "CHECK UART / POWER")
        elif any(word in lowered for word in ("timed out", "no frame", "camera request failed", "تعذر", "تعذّر")):
            lines = ("CAMERA ERROR", "PRESS PLAY AGAIN")
        elif self.pending_vision is not None:
            lines = (f"VISION {self.pending_vision[2]}", "PRESS PLAY TO OK")
        elif self.pending_stockfish_move is not None:
            if self.capture_busy:
                lines = ("CHECKING BOARD", "WAITING CAMERA")
            else:
                lines = ("CLICK TO CHECK", "PRESS REFRESH")
        elif self.engine_thinking:
            lines = ("WAIT STOCKFISH", "BLACK THINKING")
        elif self.capture_busy:
            lines = ("WAITING CAMERA", "TAKING A FRAME")
        elif self.arm_busy:
            lines = ("ARM MOVING", "PLEASE WAIT")
        elif self.board.is_game_over():
            lines = ("GAME OVER", self.board.result())
        elif not self.vision_ready and not self.board.move_stack:
            lines = ("CLICK PLAY TO", "START")
        elif self.board.turn == chess.WHITE:
            lines = ("YOUR TURN", "PRESS PLAY")
        else:
            lines = ("WAIT STOCKFISH", "BLACK TO MOVE")
        set_panel_display(*lines)

    def tick_panel_feedback(self) -> None:
        """Blink an illegal Vision result on the LCD, as the Windows app does."""
        if self.vision_feedback is None or self.vision_feedback[1] != "Illegal move  X":
            return
        now = time.monotonic()
        if now - self._panel_blink_at < 0.5:
            return
        self._panel_blink_at = now
        self._panel_blink_visible = not self._panel_blink_visible
        self._refresh_panel_display()

    def _save_vision_settings(self) -> None:
        self.vision_settings["port"] = self.vision_port
        self.vision_settings["baud"] = str(self.vision_baud)
        self.vision_settings["calibration"] = self.detector.calibration
        VISION_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        VISION_CONFIG_PATH.write_text(
            json.dumps(self.vision_settings, indent=2, ensure_ascii=False), encoding="utf-8",
        )

    def _preferred_port(self) -> str | None:
        requested = os.getenv("ARM_PORT", "").strip()
        if requested:
            return requested
        saved = self.vision_port.strip()
        ports = serial_ports()
        if saved and not saved.upper().startswith("COM") and (saved in ports or Path(saved).exists()):
            return saved
        if len(ports) == 1:
            return ports[0]
        if ports:
            return ports[0]
        return None

    def _connect(self) -> None:
        port = self._preferred_port()
        if not port:
            self._print("System", "Waiting for the Game Control ESP32 USB device…")
            self.arm_retry_at = time.monotonic() + 3.0
            return
        self.arm_port = port
        self.vision_port = port
        self.arm_config["port"] = port
        self.arm_connecting = True
        self._print("System", f"Opening shared ESP32 USB link {port} at 460800 baud…")
        self._refresh_panel_display("checking ESP32 USB connection")
        if self.camera_started_port != port:
            if self.camera_started_port:
                stop_camera_reader()
            start_camera_reader(port, self.vision_baud)
            self.camera_started_port = port
            self._print("Camera", f"Camera reader started on {port}.")
        self.hardware.connect(port, self._arm_runtime_config())

    def _arm_runtime_config(self) -> dict:
        config = json.loads(json.dumps(self.arm_config))
        config["port"] = self.arm_port or self.vision_port
        config["enabled"] = True
        # This project intentionally allows manual and Stockfish moves before
        # the desktop calibration-confirmation checkbox has been set.
        config["calibration_confirmed"] = True
        return config

    def _enable_motors(self) -> None:
        if self.arm_connected and not self.arm_armed and not self.arm_enabling:
            self.arm_enabling = True
            self.arm_enable_retry_at = time.monotonic() + 5.0
            self._print("Arm", "Connection ready; enabling all six motors…")
            self.hardware.enable(self._arm_runtime_config())

    def _start_engine(self) -> None:
        if self.engine is None:
            self._print("ERROR", "Stockfish is not installed. Install the Pi packages with install-pi.sh.")

    def _drain_logs(self) -> int:
        count = 0
        while True:
            try:
                source, message = self.log_events.get_nowait()
            except queue.Empty:
                break
            self._print(source, message)
            count += 1
        return count

    def _drain_arm_events(self) -> int:
        count = 0
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            count += 1
            kind = event[0]
            if kind == "arm_connected":
                _, connected, port, message, *armed = event
                self.arm_connecting = False
                self.arm_connected = bool(connected)
                self.arm_armed = bool(armed[0]) if armed else False
                if connected:
                    self.arm_port = str(port)
                    self.vision_port = self.arm_port
                    self.arm_config["port"] = self.arm_port
                    self._save_vision_settings()
                    self._print("Arm", message)
                    self.camera_ready = "جاهزة" in self.last_camera_status or "ready" in self.last_camera_status.lower()
                    if self.arm_armed:
                        self._refresh_panel_display("ESP32 connected; checking camera")
                    else:
                        self._enable_motors()
                else:
                    self._print("ERROR", f"Arm connection failed: {message}")
                    self.arm_retry_at = time.monotonic() + 3.0
            elif kind == "arm_armed":
                _, armed, message = event
                self.arm_enabling = False
                self.arm_armed = bool(armed)
                self._print("Arm", message)
                if not self.arm_armed:
                    self.arm_enable_retry_at = time.monotonic() + 5.0
                else:
                    self._refresh_panel_display()
                    if self.pending_stockfish_move is not None and self.stockfish_stage == "check":
                        self._print("Arm", "Motors are on; the pending move can be checked or retried.")
            elif kind == "arm_progress":
                _, request_id, step, total, move = event
                self._print("Arm", f"{move}: segment {step}/{total}")
            elif kind == "arm_move_done":
                _, request_id, move, _capture, error, uncertain = event
                if request_id != self.active_arm_request:
                    continue
                self.arm_busy = False
                self.active_arm_request = None
                move_kind = self.arm_move_kind
                self.arm_move_kind = None
                if error:
                    self._print("ERROR", f"Arm move {move} failed: {error}")
                    self._refresh_panel_display("Arm move failed")
                    if move_kind == "stockfish":
                        self.stockfish_stage = "check"
                        self.pending_action = None
                        self._print("Stockfish", "Correct the physical position if needed, then type check or press the panel Check button.")
                    elif uncertain:
                        self._print("Arm", "Position may be partial. Inspect the arm before sending another move.")
                else:
                    if move_kind == "stockfish":
                        self.stockfish_stage = "check"
                        self._print("Arm", "Move finished and returned HOME; automatic camera verification starting.")
                        self._refresh_panel_display()
                        self.pending_action = "verify"
                    elif move_kind == "stockfish_unverified":
                        self._print("DONE", f"Stockfish move {move} completed and returned HOME.")
                        self._refresh_panel_display()
                    else:
                        self._print("DONE", f"Arm completed {move} and returned HOME.")
                        self._refresh_panel_display()
            elif kind == "arm_pose_done":
                _, request_id, label, error = event
                if request_id == self.active_arm_request:
                    self.arm_busy = False
                    self.active_arm_request = None
                self._print("ERROR" if error else "DONE", str(error or f"Arm moved to {label}."))
            elif kind in ("arm_configured", "arm_axis_set", "arm_jog_done"):
                self._print("Arm", str(event[-1]))
        return count

    def _drain_panel_events(self) -> int:
        count = 0
        while True:
            try:
                button = panel_button_events.get_nowait()
            except queue.Empty:
                break
            count += 1
            self._print("Panel", button)
            self._schedule_panel_command(button)
        while True:
            try:
                debug = panel_debug_events.get_nowait()
            except queue.Empty:
                break
            if any(marker in debug for marker in (
                "ERROR", "UNKNOWN", "CAMERA_PROBE", "CAMERA_NOT_READY", "CAMERA_READY",
            )):
                self._print("Panel", debug)
        return count

    def _pump(self, *, panel: bool = True) -> int:
        count = self._drain_logs() + self._drain_arm_events()
        if panel:
            count += self._drain_panel_events()
        return count

    def _await_camera_frame(self, timeout: float = 70.0) -> np.ndarray:
        previous_id = camera_snapshot()[2]
        request_camera_frame(replace_pending=True)
        deadline = time.monotonic() + timeout
        last_status = "waiting for frame"
        while self.running and time.monotonic() < deadline:
            if self.capture_cancel.is_set():
                raise RuntimeError("Camera capture stopped by the user.")
            self._pump(panel=False)
            frame, status, frame_id = camera_snapshot()
            last_status = status
            self.last_camera_status = status
            if frame is not None and frame_id > previous_id:
                return frame
            time.sleep(0.05)
        raise TimeoutError(f"No new camera frame arrived: {last_status}")

    def _save_latest_frame(self, oriented: np.ndarray) -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        preview = draw_board_overlay(oriented, self.detector.corners, show_grid=True)
        cv2.imwrite(str(self.latest_frame_path), preview)

    def _orient(self, frame: np.ndarray) -> np.ndarray:
        return orient_camera_frame(
            frame,
            mirror=bool(self.vision_settings.get("mirror", True)),
            flip=bool(self.vision_settings.get("flip", False)),
            rotate_ccw=int(self.vision_settings.get("rotate_ccw", 90)),
        )

    def _capture_one_clear(self) -> np.ndarray:
        """Request one frame and stop if it is unclear. Windows does not retry in the background."""
        frame = self._await_camera_frame()
        oriented = self._orient(frame)
        self._save_latest_frame(oriented)
        warped = self.detector.warp(oriented)
        self.latest_grid = self.detector.occupancy_grid(warped).copy() if warped is not None else None
        if warped is None:
            vision_log("Rejected: board not found")
            raise RuntimeError("board not found")
        quality_ok, quality_reason = self.detector.inspect_quality(warped, self.detector.baseline_frame)
        if not quality_ok:
            vision_log(f"Rejected: {quality_reason}")
            raise RuntimeError(quality_reason)
        return warped

    def _capture_frames(self, count: int) -> list[np.ndarray]:
        """Collect clear frames in order. One rejected frame aborts the whole capture."""
        self.capture_cancel.clear()
        self.detector.clear_frames()
        results = []
        needed = max(1, count)
        for index in range(needed):
            warped = self._capture_one_clear()
            self.detector.push_warped(warped)
            results.append(warped)
            if index + 1 < needed:
                self._print("Camera", f"Clear frame {index + 1}/{needed}")
        return results

    def _expected_grid(self, position: chess.Board | None = None) -> np.ndarray:
        grid = np.zeros((8, 8), dtype=np.uint8)
        position = position or self.board
        for row in range(8):
            for col in range(8):
                name = square_name_from_image_cell(row, col, self.detector.orientation)
                piece = position.piece_at(chess.parse_square(name))
                if piece is not None:
                    grid[row, col] = 1 if piece.color == chess.WHITE else 2
        return grid

    def _occupancy_candidate(self) -> VisionDecision | None:
        """Recover a move when the live 8x8 map sees it but frame deltas do not."""
        observed = self.latest_grid
        if observed is None or observed.shape != (8, 8):
            return None
        observed = np.asarray(observed, dtype=np.uint8)
        expected = self._expected_grid()
        baseline = self.detector.baseline_frame
        if baseline is None:
            return None
        before_seen = self.detector.occupancy_grid(baseline)
        candidates: set[tuple[str, str]] = set()
        for move in self.board.legal_moves:
            source = chess.square_name(move.from_square)
            destination = chess.square_name(move.to_square)
            predicted_position = self.board.copy(stack=False)
            predicted_position.push(move)
            predicted = self._expected_grid(predicted_position)
            changed = {tuple(int(v) for v in rc) for rc in np.argwhere(predicted != expected)}
            if not changed:
                continue
            # Uncertain cells (3/4) are wildcards: they neither support nor
            # veto a candidate. Confirmed mismatches still disqualify it, and
            # at least one fully confirmed agreement is required.
            veto = False
            confirmed_agreements = 0
            for row, col in changed:
                before_value = int(before_seen[row, col])
                observed_value = int(observed[row, col])
                if before_value in (3, 4) or observed_value in (3, 4):
                    continue
                if before_value != int(expected[row, col]) or observed_value != int(predicted[row, col]):
                    veto = True
                    break
                confirmed_agreements += 1
            if veto or confirmed_agreements == 0:
                continue
            candidates.add((source, destination))
        if len(candidates) != 1:
            return None
        source, destination = next(iter(candidates))
        command = f"{source}-->{destination}"
        return VisionDecision(
            kind="move",
            move=VisionMove(source, destination),
            confidence=0.75,
            squares=[source, destination],
            reason="recovered from the known occupancy-map squares",
            message=f"Occupancy map candidate: {command}",
        )

    def toggle_play(self) -> None:
        """Same Play button path as the Windows app: baseline, then one-frame detect and immediate legal check."""
        if self.pending_stockfish_move is not None:
            if self.stockfish_stage == "check":
                self._verify_stockfish()
            elif self.stockfish_stage == "capturing":
                self._print("System", "Check is already running. Wait for the camera result.")
            else:
                self._print("System", "Wait until Stockfish's move is ready to check.")
            return
        if self.pending_vision is not None:
            self._review_pending_vision_move()
            return
        if self.capture_busy:
            self.capture_cancel.set()
            from vision.vision_camera import cancel_camera_frame_requests
            cancel_camera_frame_requests()
            self._print("System", "Play stopped")
            return
        if self.arm_busy or self.engine_thinking:
            self._print("System", "Wait for Stockfish's physical move check to finish before starting Vision play.")
            return
        if not self.vision_ready or not self.detector.calibrated:
            if self.detector.corners is not None or self.detector.calibration.get("manual_corners"):
                self._capture_baseline()
            else:
                self._print("Vision", "Select the four board corners, then press Play.")
            return
        self.vision_feedback = None
        self._detect_move()

    def _play(self) -> None:
        self.toggle_play()

    def _capture_baseline(self) -> None:
        self.capture_busy = True
        self.vision_feedback = None
        self._refresh_panel_display()
        try:
            self._print("Vision", "Capturing the starting board baseline…")
            warped = self._capture_frames(1)[0]
            self.detector.calibrate_warped(warped, "start")
            self.vision_ready = True
            self.latest_grid = self.detector.occupancy_grid(warped).copy()
            self._save_vision_settings()
            self._print("Vision", "Starting frame saved. Press Play or Refresh when you want to search for a move.")
        except Exception as exc:
            self.detector.clear_frames()
            self._print("Vision", f"Frame was unclear ({exc}); the baseline was kept. Adjust the board or camera, then press Play again.")
        finally:
            self.capture_busy = False
            self._refresh_panel_display()

    def _refresh(self) -> None:
        if self.arm_busy or self.engine_thinking or self.stockfish_stage == "arm_moving":
            self._print("System", "Wait for the arm to return HOME before checking the board.")
            return
        if self.pending_stockfish_move is not None and self.stockfish_stage == "check":
            self._verify_stockfish()
            return
        if self.pending_vision is not None:
            self._review_pending_vision_move()
            return
        if not self.vision_ready or not self.detector.calibrated:
            self._print("System", "Capture the starting baseline with PLAY before using refresh.")
            return
        if self.capture_busy:
            return
        self.vision_feedback = None
        self._detect_move()

    def _detect_move(self) -> None:
        self.capture_busy = True
        self._refresh_panel_display()
        try:
            warped = self._capture_frames(1)[0]
            self.detector.push_warped(warped)
            decision = self.detector.decide()
            recovered = self._occupancy_candidate()
            if recovered is not None and (
                decision.kind != "move" or decision.move is None
                or decision.move.uci() != recovered.move.uci()
            ):
                decision = recovered
                vision_log(f"Recovered move candidate from occupancy map: {decision.move.command}")
            self.latest_grid = self.detector.occupancy_grid(warped).copy()
            self._print("Vision", decision.message)
            if decision.kind == "move" and decision.move is not None:
                command = decision.move.command
                self.pending_vision = (decision, warped.copy(), command)
                self.detector.clear_frames()
                vision_log(f"Detected move; checking legality immediately: {command}")
                self.capture_busy = False
                self._review_pending_vision_move()
                return
            if decision.kind in ("move", "ambiguous"):
                self._print("Vision", "Visual changes do not match a legal move; waiting for correction.")
            self.detector.clear_frames()
            self._print("Vision", "No legal move detected in this frame. Correct the physical move, then press Play / Refresh again.")
        except Exception as exc:
            self.detector.clear_frames()
            if self.capture_cancel.is_set():
                self._print("Vision", "Camera capture stopped. The previous baseline was kept; press Play when ready.")
            else:
                self._print("Vision", f"Frame was unclear ({exc}); the baseline was kept. Adjust the board or camera, then press Play again.")
        finally:
            self.capture_busy = False
            self._refresh_panel_display()

    def _accept_vision(self) -> None:
        self._review_pending_vision_move()

    def _review_pending_vision_move(self) -> None:
        proposal = self.pending_vision
        if proposal is None:
            self._print("System", "There is no vision candidate to accept.")
            return
        decision, warped, command = proposal
        self.pending_vision = None
        self.vision_feedback = None
        try:
            detected_move = chess.Move.from_uci(decision.move.uci()) if decision.move is not None else None
        except (AttributeError, ValueError):
            detected_move = None
        legal_move = self._legalize(detected_move) if detected_move is not None else None
        if legal_move is None or legal_move not in self.board.legal_moves:
            self.vision_feedback = (command.upper(), "Illegal move  X")
            self._panel_blink_visible = True
            self._panel_blink_at = time.monotonic()
            message = f"Vision proposed {command}; the move is illegal in this position."
            self._print("Vision", f"rejected {command}: illegal in the current position.")
            self._print("Vision", message)
            self._refresh_panel_display()
            return
        accepted = self.commit_human(legal_move, source_name="Vision", vision_baseline=warped)
        if accepted:
            return
        self.vision_feedback = (f"REJECTED {command}", "PRESS PLAY AGAIN")
        self._print("Vision", f"Vision move {command} was not applied. Check the game status and try again.")
        self._refresh_panel_display()

    def _legalize(self, move: chess.Move) -> chess.Move | None:
        if move in self.board.legal_moves:
            return move
        piece = self.board.piece_at(move.from_square)
        if piece is None or piece.piece_type != chess.PAWN:
            return None
        if chess.square_rank(move.to_square) not in (0, 7):
            return None
        for promotion in (move.promotion, chess.QUEEN, chess.ROOK, chess.BISHOP, chess.KNIGHT):
            if promotion is None:
                continue
            promoted = chess.Move(move.from_square, move.to_square, promotion=promotion)
            if promoted in self.board.legal_moves:
                if move.promotion is None:
                    self._print("Vision", f"Promotion not specified; using {chess.piece_name(promotion)}.")
                return promoted
        return None

    def commit_human(self, move: chess.Move, *, source_name: str = "User",
                     vision_baseline: np.ndarray | None = None) -> bool:
        if self.pending_vision is not None:
            self._print("Vision", "Review the pending Vision move with Play before entering another move.")
            return False
        self.vision_feedback = None
        if self.arm_busy or self.engine_thinking or self.pending_stockfish_move is not None:
            self._print("System", "Wait for the arm or the engine to finish.")
            return False
        legal = self._legalize(move)
        if legal is None or legal not in self.board.legal_moves:
            self._print("Game", f"rejected {move.uci()}: illegal in the current position.")
            return False
        self.board.push(legal)
        if vision_baseline is not None:
            self.pending_vision_baseline = vision_baseline.copy()
        san = self.board.peek()
        self._print("Game", f"{source_name}> applied {legal.uci()} ({san})")
        if self.board.is_game_over():
            self._print("Game", f"Game over: {self.board.result()}.")
            self._discard_pending_vision_baseline(
                "Game ended before Stockfish played; the previous camera baseline was kept."
            )
            return True
        if self.board.turn == chess.BLACK:
            self._stockfish_reply()
        elif vision_baseline is not None:
            self._commit_pending_vision_baseline()
        else:
            self._refresh_panel_display()
        return True

    def _commit_pending_vision_baseline(self) -> None:
        if self.pending_vision_baseline is None:
            return
        if not self.detector.commit_baseline(self.pending_vision_baseline):
            self._discard_pending_vision_baseline(
                "Analyzed frame failed baseline quality validation; previous baseline preserved."
            )
            return
        self.pending_vision_baseline = None
        self._print("Vision", "Accepted analyzed frame saved after Stockfish completed its reply.")

    def _discard_pending_vision_baseline(self, message: str) -> None:
        if self.pending_vision_baseline is None:
            return
        self.pending_vision_baseline = None
        self._print("Vision", message)

    def apply_manual_corners(self, oriented: np.ndarray, points) -> str:
        """Save corners and, when the frame is clear, use it as the start baseline."""
        previous_corners = self.detector.corners.copy() if self.detector.corners is not None else None
        previous_calibration = dict(self.detector.calibration)
        try:
            self.detector.set_manual_corners(oriented, points)
            warped = self.detector.warp(oriented)
            if warped is None:
                raise ValueError("Could not rectify the board from those corners.")
        except ValueError as exc:
            self.detector.corners = previous_corners
            self.detector.calibration = previous_calibration
            raise ValueError(str(exc)) from exc
        quality_ok, quality_reason = self.detector.inspect_quality(warped, self.detector.baseline_frame)
        if not quality_ok:
            self._save_vision_settings()
            self.vision_ready = False
            self.latest_grid = None
            message = (
                f"Board corners saved, but this frame cannot be the baseline ({quality_reason}). "
                "Refocus the camera, then press Play."
            )
            vision_log(f"Manual board corners saved; baseline capture still needed ({quality_reason}).")
            self._print("Vision", message)
            self._save_latest_frame(oriented)
            return message
        try:
            self.detector.calibrate_warped(warped, "start")
        except ValueError as exc:
            self.detector.corners = previous_corners
            self.detector.calibration = previous_calibration
            raise ValueError(str(exc)) from exc
        self._save_vision_settings()
        self.vision_ready = True
        self.latest_grid = self.detector.occupancy_grid(warped).copy()
        self._save_latest_frame(oriented)
        vision_log("Manual board corners saved; no automatic edge detection is used.")
        message = "Board edges saved. Press Play or Refresh when you want to search for a move."
        self._print("Vision", message)
        return message

    def _stockfish_reply(self) -> bool:
        if self.engine is None:
            self._print("ERROR", "Stockfish is missing; install-pi.sh must install it before engine replies can run.")
            self._discard_pending_vision_baseline(
                "Stockfish could not start; the previous vision baseline is preserved."
            )
            return False
        if self.board.is_game_over():
            self._discard_pending_vision_baseline(
                "Game ended before Stockfish played; the previous camera baseline was kept."
            )
            self._print("Game", f"Game over: {self.board.result()}.")
            return False
        game_generation = self.game_generation
        self._print("Stockfish", "Thinking…")
        self.engine_thinking = True
        self._refresh_panel_display()
        request = self.engine.request_move(self.board.copy(stack=True), level=self.skill, move_time_ms=self.think_ms)
        move, error = request.wait()
        self.engine_thinking = False
        if game_generation != self.game_generation:
            self._discard_pending_vision_baseline(
                "Game changed while Stockfish was thinking; the previous camera baseline was kept."
            )
            self._refresh_panel_display()
            return False
        self.evaluation = request.evaluation
        self._refresh_panel_display()
        if error or move is None or move not in self.board.legal_moves:
            self._print("Stockfish", f"rejected reply: {error or 'no legal move returned'}; vision frame discarded.")
            self._discard_pending_vision_baseline(
                "Stockfish rejected its reply; detected frame discarded and previous camera baseline kept."
            )
            return False
        self._dispatch_stockfish_move(move)
        return True

    @staticmethod
    def _piece_side(piece: chess.Piece | None) -> str | None:
        if piece is None:
            return None
        return "أبيض" if piece.color == chess.WHITE else "أسود"

    def _dispatch_stockfish_move(self, move: chess.Move) -> None:
        if move not in self.board.legal_moves:
            self._print("ERROR", f"Stockfish move {move.uci()} is no longer legal.")
            return
        position = self.board.copy(stack=True)
        after = position.copy(stack=True)
        san = position.san(move)
        after.push(move)
        command = f"{chess.square_name(move.from_square)}-->{chess.square_name(move.to_square)}"
        self._print("Stockfish", f"best move {command} ({san})")
        before_map, after_map = position.piece_map(), after.piece_map()
        self.pending_stockfish_expected_sides = {
            chess.square_name(square): (self._piece_side(before_map.get(square)), self._piece_side(after_map.get(square)))
            for square in before_map.keys() | after_map.keys()
            if before_map.get(square) != after_map.get(square)
        }
        self.pending_stockfish_position = position
        self.pending_stockfish_move = move
        self.stockfish_stage = "check"
        self.board.push(move)
        if not self.arm_connected or not self.arm_armed:
            self._print("ERROR", "Arm is not ready. After the arm connects, type retry-arm or move it manually and type check.")
            return
        self._send_stockfish_to_arm()

    def _send_stockfish_to_arm(self) -> None:
        move = self.pending_stockfish_move
        position = self.pending_stockfish_position
        if move is None or position is None:
            self._print("System", "No Stockfish move is waiting for the arm.")
            return
        if not self.arm_connected or not self.arm_armed:
            self._print("ERROR", "Arm is not connected with motors active.")
            self.stockfish_stage = "check"
            return
        if self.arm_busy:
            self._print("ERROR", "Arm is busy.")
            return
        self.arm_request_id += 1
        self.active_arm_request = self.arm_request_id
        self.arm_move_kind = "stockfish"
        self.arm_busy = True
        self.stockfish_stage = "arm_moving"
        self.hardware.move(position, move, self._arm_runtime_config(), self.capture_index, self.arm_request_id)
        command = f"{chess.square_name(move.from_square)}-->{chess.square_name(move.to_square)}"
        self._print("Arm", f"Executing Stockfish move {command}.")
        self._refresh_panel_display()

    def _verify_stockfish(self) -> None:
        move = self.pending_stockfish_move
        baseline = self.pending_vision_baseline
        if baseline is None:
            baseline = self.detector.baseline_frame
        expected_sides = self.pending_stockfish_expected_sides
        if move is None:
            self._print("System", "There is no Stockfish move waiting for verification.")
            return
        if baseline is None or expected_sides is None:
            self._print("ERROR", "Verification has no saved camera baseline. Reset the board and type new then play.")
            return
        self.capture_busy = True
        self.stockfish_stage = "capturing"
        self.vision_feedback = None
        self._refresh_panel_display()
        try:
            # Retry the camera burst when the first attempt fails: the bridge
            # resets the ESP32-CAM automatically after repeated frame failures,
            # so a transient lockup should not abort the whole verification.
            # Two frames suffice: confirmation needs 2/2 votes, and the third
            # historical sample added camera time without adding certainty.
            samples: list[np.ndarray] = []
            capture_error: Exception | None = None
            for attempt in range(3):
                try:
                    samples = self._capture_frames(3)
                    capture_error = None
                    break
                except Exception as exc:
                    capture_error = exc
                    self._print("Vision", f"Verification capture attempt {attempt + 1}/3 failed ({exc}); retrying…")
                    time.sleep(1.0)
            if capture_error is not None:
                raise capture_error
            self.latest_grid = self.detector.occupancy_grid(samples[-1]).copy()
            squares = (chess.square_name(move.from_square), chess.square_name(move.to_square))
            moving_piece = (self.pending_stockfish_position or self.board).piece_at(move.from_square)
            allow_black = moving_piece is not None and moving_piece.color == chess.BLACK
            checks = []
            occupancy_checks = 0
            expected_visible = {
                square for square, (old_side, new_side) in expected_sides.items()
                if old_side != new_side
            }
            for sample in samples:
                observed = self.detector.materially_changed_squares(baseline, sample)
                occupancy_confirmed = self.detector.confirms_occupancy_transition(
                    baseline, sample, expected_sides,
                )
                occupancy_checks += int(occupancy_confirmed)
                confirmed = occupancy_confirmed or self.detector.confirms_move_transition(
                    baseline, sample, expected_sides, squares, allow_black_side_ambiguity=allow_black,
                )
                checks.append((sample, observed, confirmed))
                required_votes = len(checks) // 2 + 1
                if len([item for item in checks if item[2]]) >= required_votes and len(checks) < len(samples):
                    # Early exit: the remaining samples cannot change the
                    # outcome, so skip their camera time and analysis cost.
                    break
            confirmed_checks = [item for item in checks if item[2]]
            observed_squares = set().union(*(item[1] for item in checks))
            required_votes = len(checks) // 2 + 1
            if len(confirmed_checks) >= required_votes:
                if occupancy_checks >= required_votes:
                    vision_log("Stockfish move confirmed by Occupancy 8x8; unrelated square changes were ignored")
                if self.pending_vision_baseline is not None:
                    accepted_frame = self.detector.compose_move_scoped_frame(
                        baseline, confirmed_checks[-1][0], expected_visible
                    )
                else:
                    accepted_frame = confirmed_checks[-1][0]
                if not self.detector.commit_baseline(accepted_frame):
                    raise RuntimeError("The move matched, but the frame could not be saved as the new baseline.")
                self.pending_stockfish_move = None
                self.pending_stockfish_position = None
                self.pending_stockfish_expected_sides = None
                self.pending_vision_baseline = None
                self.stockfish_stage = None
                self._save_vision_settings()
                self.latest_grid = self.detector.occupancy_grid(accepted_frame).copy()
                san = self.board.peek()
                self._print("Vision", f"Verified visually: Stockfish's {san} was completed. This frame is saved as the baseline for the next move.")
                self._refresh_panel_display()
                if self.board.is_game_over():
                    self._print("Game", f"Game over: {self.board.result()}.")
                return
            expected_text = ", ".join(sorted(expected_visible)) or "none"
            observed_text = ", ".join(sorted(observed_squares & expected_visible)) or "none"
            vision_log(f"Rejected Stockfish verification: expected [{expected_text}], observed [{observed_text}]")
            self._print(
                "Vision",
                f"Stockfish move {move.uci()} not confirmed. Expected changed squares: {expected_text}; "
                f"camera saw: {observed_text}; occupancy confirmed {len(confirmed_checks)}/{len(checks)} frames. "
                "Correct the physical board, then press Check again.",
            )
            self.stockfish_stage = "check"
            self._refresh_panel_display()
        except Exception as exc:
            self.stockfish_stage = "check"
            self._print("Vision", f"Frame was unclear ({exc}). Fix the camera or board, then press Check again.")
            self._refresh_panel_display("camera check failed")
        finally:
            self.capture_busy = False
            self._refresh_panel_display()

    def _manual_game_move(self, text: str) -> None:
        if self.capture_busy:
            self._print("System", "Wait for the camera capture to finish.")
            return
        try:
            move = self.board.parse_san(text.strip())
        except ValueError:
            try:
                move = chess.Move.from_uci(text.replace("-->", "").replace("-", "").strip().lower())
            except ValueError:
                self._print("ERROR", "Could not read that move. Use e2e4 or Nf3.")
                return
        self.commit_human(move, source_name="User")

    def _new_game(self) -> None:
        if self.arm_busy or self.engine_thinking:
            self._print("System", "Wait for the arm and Stockfish to finish before starting a new game.")
            return
        if self.pending_stockfish_move is not None:
            self._print("Game", "Pending Stockfish verification cancelled by New game.")
        self.board = chess.Board()
        self.game_generation += 1
        self.detector = OccupancyDetector({
            "orientation": self.orientation,
            "debug_occupancy": bool(self.vision_settings.get("debug_occupancy", False)),
            "average_frames": int(self.vision_settings.get("average_frames") or 1),
            "calibration": self.vision_settings.get("calibration", {}),
        })
        self.latest_grid = None
        self.vision_ready = False
        self.pending_vision = None
        self.pending_vision_baseline = None
        self.vision_feedback = None
        self.pending_stockfish_move = None
        self.pending_stockfish_position = None
        self.pending_stockfish_expected_sides = None
        self.stockfish_stage = None
        self.capture_cancel.set()
        self._print("Game", "new game started; camera baseline may need resync.")
        self._print("System", "New game. Reset the physical board, then press Play to capture a fresh baseline.")
        self._refresh_panel_display()

    def reset_after_usb_removal(self) -> None:
        """Clear a game whose arm/camera bridge was physically unplugged."""
        from vision.vision_camera import cancel_camera_frame_requests

        self.game_generation += 1
        self.capture_cancel.set()
        cancel_camera_frame_requests()
        stop_camera_reader()
        self.camera_started_port = ""
        self.hardware.stop()
        self.hardware.disconnect()
        self.board = chess.Board()
        self.detector = OccupancyDetector({
            "orientation": self.orientation,
            "debug_occupancy": bool(self.vision_settings.get("debug_occupancy", False)),
            "average_frames": int(self.vision_settings.get("average_frames") or 1),
            "calibration": self.vision_settings.get("calibration", {}),
        })
        self.latest_grid = None
        self.vision_ready = False
        self.pending_vision = None
        self.pending_vision_baseline = None
        self.vision_feedback = None
        self.pending_stockfish_move = None
        self.pending_stockfish_position = None
        self.pending_stockfish_expected_sides = None
        self.stockfish_stage = None
        self.pending_action = None
        self.arm_request_id += 1
        self.active_arm_request = None
        self.arm_move_kind = None
        self.arm_busy = False
        self.arm_connected = False
        self.arm_connecting = False
        self.arm_armed = False
        self.arm_enabling = False
        self.arm_port = ""
        self.capture_busy = False
        self.engine_thinking = False
        self.arm_retry_at = time.monotonic() + 1.0
        self._print("System", "USB bridge removed; game reset. Waiting for automatic reconnection.")

    def _manual_board_move(self, uci: str) -> None:
        """Apply a move selected on the web chessboard, like a desktop board click."""
        if self.capture_busy:
            self._print("ERROR", "Wait for the arm, camera, and Stockfish move to finish.")
            return
        try:
            move = chess.Move.from_uci(str(uci).strip().lower())
        except ValueError:
            self._print("ERROR", "Could not read that board move.")
            return
        self.commit_human(move, source_name="User")

    def _undo_turn(self) -> None:
        if self.arm_busy or self.capture_busy or self.pending_stockfish_move is not None:
            self._print("ERROR", "Wait for the arm, camera, Stockfish, and the physical move check to finish.")
            return
        if not self.board.move_stack:
            self._print("Game", "There is no turn to undo.")
            return
        self.board.pop()
        if self.board.turn == chess.BLACK and self.board.move_stack:
            self.board.pop()
        self.detector.clear_frames()
        self._save_vision_settings()
        self._print("Game", "Undid the last turn; camera baseline was left unchanged.")

    def _resync(self) -> None:
        if self.capture_busy or self.pending_stockfish_move is not None:
            self._print("ERROR", "Finish the current camera or Stockfish move check before resyncing.")
            return
        self.capture_busy = True
        try:
            warped = self._capture_frames(1)[0]
            self.detector.push_warped(warped)
            decision = self.detector.resync()
            self._print("Vision", decision.message)
            if decision.kind != "resync":
                return
            self.latest_grid = self.detector.occupancy_grid(warped).copy()
            self.vision_ready = True
            self._save_vision_settings()
        except Exception as exc:
            self._print("ERROR", f"Camera resync failed: {exc}")
        finally:
            self.capture_busy = False

    def _status(self) -> None:
        _frame, camera_status, _frame_id = camera_snapshot()
        engine_status = self.engine_name if self.engine else "missing"
        arm_status = "moving" if self.arm_busy else "motors ON" if self.arm_armed else "connecting" if self.arm_connecting else "offline"
        self._print("Status", f"arm={arm_status} port={self.arm_port or '—'}; camera={camera_status}; stockfish={engine_status}")
        self._print("Status", f"game={'White' if self.board.turn else 'Black'} to move; baseline={'ready' if self.detector.calibrated else 'not set'}; auto arm=ON")

    def _command(self, raw: str) -> None:
        command = raw.strip()
        if not command:
            return
        lowered = command.lower()
        if lowered in ("help", "?"):
            self._print("Help", "play = baseline, then detect and apply a legal move · refresh = detect · check = verify Stockfish")
            self._print("Help", "check = verify Stockfish move · new · board · moves · move e2e4 · a1-->a3 (arm test)")
            self._print("Help", "home · stop · status · ports · frame (save latest image) · retry-arm · enable")
        elif lowered in ("play", "start"):
            self._play()
        elif lowered in ("refresh", "scan"):
            self._refresh()
        elif lowered in ("accept", "ok", "yes"):
            self._accept_vision()
        elif lowered in ("reject", "no"):
            self.pending_vision = None
            self._print("Vision", "Candidate rejected. Baseline unchanged; correct the board and refresh again.")
        elif lowered in ("check", "check again"):
            if self.stockfish_stage == "arm_moving":
                self._print("System", "The arm is still moving; verification will start after it returns HOME.")
            elif self.pending_stockfish_move is not None:
                self._verify_stockfish()
            else:
                self._print("System", "No Stockfish move is waiting for camera verification.")
        elif lowered in ("new", "new game"):
            self._new_game()
        elif lowered in ("board", "position"):
            self._print("Board", "\n" + str(self.board))
        elif lowered in ("moves", "history"):
            self._print("Moves", " ".join(f"{i // 2 + 1}. {san}" if i % 2 == 0 else san for i, san in enumerate(self._san_moves())) or "No moves yet.")
        elif lowered.startswith("move "):
            self._manual_game_move(command[5:])
        elif lowered.startswith("game "):
            self._manual_game_move(command[5:])
        elif lowered == "frame":
            try:
                self._capture_one_clear()
                self._print("Camera", f"Saved latest oriented frame to {self.latest_frame_path} (copy it with scp to view).")
            except Exception as exc:
                self._print("ERROR", f"Frame capture failed: {exc}")
        elif lowered == "status":
            self._status()
        elif lowered == "ports":
            ports = serial_ports()
            self._print("System", ", ".join(ports) if ports else "No USB serial devices detected.")
        elif lowered in ("connect", "reconnect", "retry-arm"):
            if self.arm_connecting:
                self._print("System", "Arm connection attempt is already running.")
            elif not self.arm_connected:
                self.arm_retry_at = 0.0
            elif self.pending_stockfish_move is not None and not self.arm_busy:
                self._send_stockfish_to_arm()
            else:
                self._print("System", "Arm is already connected.")
        elif lowered == "enable":
            self._enable_motors()
        elif lowered == "stop":
            self.hardware.stop()
            self._print("Arm", "STOP sent.")
        elif lowered == "home":
            if not self.arm_connected or not self.arm_armed:
                self._print("ERROR", "Arm is not ready; HOME was not sent.")
            elif self.arm_busy:
                self._print("ERROR", "Arm is busy.")
            else:
                self.arm_request_id += 1
                self.active_arm_request = self.arm_request_id
                self.arm_move_kind = "manual"
                self.arm_busy = True
                angles = [float(axis["home"]) for axis in self.arm_config["axes"]]
                self.hardware.set_pose(angles, self._arm_runtime_config(), self.arm_request_id, "HOME")
                self._print("Arm", "Moving to HOME…")
        elif lowered == "clear":
            print("\033[2J\033[H", end="", flush=True)
        elif lowered in ("exit", "quit"):
            self._print("System", "The service stays alive. Detach SSH with Ctrl+B then D.")
        else:
            self._submit_manual_arm(command[4:].strip() if lowered.startswith("arm ") else command)

    def _san_moves(self) -> list[str]:
        scratch = chess.Board()
        result = []
        for move in self.board.move_stack:
            result.append(scratch.san(move))
            scratch.push(move)
        return result

    def _submit_manual_arm(self, command: str) -> None:
        match = MOVE_RE.fullmatch(command)
        if not match:
            self._print("ERROR", "Unknown command. Type help. Move syntax: a1-->a3.")
            return
        source, destination = (part.lower() for part in match.groups())
        if source == destination or not self.arm_connected or not self.arm_armed or self.arm_busy:
            self._print("ERROR", "Choose different squares and make sure the arm is ready and idle.")
            return
        self.arm_request_id += 1
        self.active_arm_request = self.arm_request_id
        self.arm_move_kind = "manual"
        self.arm_busy = True
        self._print("Input", f"{source}-->{destination}")
        self.hardware.move_squares(source, destination, self._arm_runtime_config(), self.arm_request_id)

    def _schedule_panel_command(self, button: str) -> None:
        if button == "REFRESH_CHECK":
            if self.pending_stockfish_move is not None:
                if self.stockfish_stage == "check":
                    self.pending_action = "check"
                else:
                    self._print("System", "Wait for Stockfish's move or the current check to finish.")
            elif self.pending_vision is not None:
                self._print("Vision", "A Vision move is waiting for review. Press Play/Stop to accept or reject it.")
            elif self.capture_busy:
                self._print("System", "Play is running. Use the Play/Stop button to stop it.")
            elif not self.vision_ready:
                self._print("System", "Press Play/Stop first to start and calibrate the camera.")
            else:
                self.pending_action = "refresh"
        elif button == "PLAY_STOP":
            if self.pending_stockfish_move is not None:
                self._print("System", "Stockfish's move is waiting for verification. Press Refresh/Check.")
            elif self.pending_vision is not None:
                self.pending_action = "accept"
            elif self.capture_busy:
                self.capture_cancel.set()
                from vision.vision_camera import cancel_camera_frame_requests
                cancel_camera_frame_requests()
                self._print("System", "Stopping the current camera capture.")
            elif self.arm_busy or self.engine_thinking:
                self._print("System", "Wait for Stockfish's physical move check to finish before starting Vision play.")
            elif not self.vision_ready or self.board.turn == chess.WHITE:
                self.pending_action = "play"
            else:
                self._print("System", "Wait for Stockfish's turn to finish, then press PLAY to detect your move.")

    def _run_pending_action(self) -> None:
        action = self.pending_action
        if action is None:
            return
        self.pending_action = None
        if action == "play":
            self._play()
        elif action == "refresh":
            self._refresh()
        elif action == "accept":
            self._accept_vision()
        elif action == "verify":
            self._verify_stockfish()
        elif action == "check":
            self._verify_stockfish()

    def run(self) -> None:
        print("Chess Arm · Raspberry Pi full headless mode", flush=True)
        print("USB, camera, and motors start automatically. Type help for commands.", flush=True)
        print("White move: move the piece, then press Play. A legal Vision move is applied immediately.", flush=True)
        if self.engine is None:
            self._print("ERROR", "Stockfish not found. It will be installed by install-pi.sh.")
        print("> ", end="", flush=True)
        while self.running:
            now = time.monotonic()
            if not self.arm_connected and not self.arm_connecting and now >= self.arm_retry_at:
                self._connect()
            if self.arm_connected and not self.arm_armed and not self.arm_enabling and now >= self.arm_enable_retry_at:
                self._enable_motors()
            count = self._pump()
            self.tick_panel_feedback()
            self._run_pending_action()
            if count:
                print("> ", end="", flush=True)
            try:
                ready, _, _ = select.select([sys.stdin], [], [], 0.15)
            except (OSError, ValueError):
                ready = []
                time.sleep(0.2)
            if ready:
                line = sys.stdin.readline()
                if line:
                    self._command(line)
                    if self.running:
                        print("> ", end="", flush=True)

    def shutdown(self) -> None:
        self.running = False
        stop_camera_reader()
        self.hardware.stop()
        if self.arm_connected and self.arm_armed:
            self.hardware.disable()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                self._pump(panel=False)
                time.sleep(0.05)
        self.hardware.disconnect()
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and self.hardware.connected:
            self._pump(panel=False)
            time.sleep(0.05)
        if self.engine is not None:
            self.engine.shutdown()


def main() -> None:
    app = PiChessArm()

    def stop(_signum, _frame):
        app.running = False

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    try:
        app.run()
    finally:
        app.shutdown()


if __name__ == "__main__":
    main()
