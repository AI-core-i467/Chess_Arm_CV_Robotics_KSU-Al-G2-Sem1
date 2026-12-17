"""Chess Arm window: play, vision, and arm pages sharing one game."""

from __future__ import annotations

import json
import os
import platform
import queue
import re
import shutil
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

import chess
import cv2
import numpy as np

from arm_control import (
    ArmHardware,
    ArmPlanner,
    ArmPlanningError,
    load_arm_config,
    save_arm_config,
    serial_ports,
)
from board_2d import Board2DView
from engine_uci import LocalUciEngine, PersistentUciEngine
from ui.arm_page import ArmPage
from ui.play_page import PlayPage
from ui.terminal import UnifiedTerminal
from ui.theme import FONT_BOLD, FONT_TITLE, UI, apply_theme
from ui.vision_page import VisionPage
from ui.widgets import status_chip
from vision.board_geometry import (
    BOARD_CORNER_OPTIONS,
    FILES_AXIS_OPTIONS,
    detect_board,
    draw_board_overlay,
    orient_camera_frame,
    orientation_text,
    square_name_from_image_cell,
)
from vision.detector import (
    OccupancyDetector,
    VisionDecision,
    VisionMove,
    subscribe_vision_log,
    vision_log,
)
from vision.vision_camera import (
    camera_snapshot,
    panel_button_events,
    panel_debug_events,
    request_camera_frame,
    set_panel_display,
    start_camera_reader,
    stop_camera_reader,
)

ROOT = Path(__file__).resolve().parent.parent
ENGINE_CONFIG_PATH = ROOT / "config" / "engine.json"
VISION_CONFIG_PATH = ROOT / "config" / "vision.json"
VISION_DEFAULTS = {
    "port": "COM11",
    "baud": "460800",
    "a1_corner": "أسفل يمين",
    "files_axis": "رأسي",
    "show_grid": True,
    "mirror": True,
    "flip": False,
    "rotate_ccw": 90,
    "debug_occupancy": False,
    "verify_stockfish_moves": True,
    "average_frames": 1,
    "calibration": {},
}
STOCKFISH_ARM_EXECUTION_AVAILABLE = True


def load_vision_settings() -> dict:
    """Load vision.json, keeping unknown values out and filling new keys."""
    settings = dict(VISION_DEFAULTS)
    try:
        saved = json.loads(VISION_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
    if isinstance(saved, dict):
        for key in VISION_DEFAULTS:
            if key in saved:
                settings[key] = saved[key]
    if os.name != "nt" and str(settings.get("port", "")).upper().startswith("COM"):
        available_ports = serial_ports()
        settings["port"] = available_ports[0] if available_ports else "/dev/ttyACM0"
    if settings["a1_corner"] not in BOARD_CORNER_OPTIONS:
        settings["a1_corner"] = VISION_DEFAULTS["a1_corner"]
    if settings["files_axis"] not in FILES_AXIS_OPTIONS:
        settings["files_axis"] = VISION_DEFAULTS["files_axis"]
    if str(settings["baud"]) not in ("460800", "230400", "115200"):
        settings["baud"] = VISION_DEFAULTS["baud"]
    if not isinstance(settings.get("calibration"), dict):
        settings["calibration"] = {}
    try:
        settings["rotate_ccw"] = int(settings["rotate_ccw"]) % 360
    except (TypeError, ValueError):
        settings["rotate_ccw"] = 90
    # Older settings files may still request a burst; this app now captures
    # one frame per attempt and retries only when that frame fails quality.
    settings["average_frames"] = 1
    # Stockfish replies are always verified against the camera after the arm
    # returns HOME. Keep the old key for compatibility with existing config.
    settings["verify_stockfish_moves"] = True
    return settings


def stockfish_path() -> str | None:
    """Find a Stockfish binary from the environment, config, or engines/."""
    configured = os.getenv("STOCKFISH_PATH")
    candidates = [configured] if configured else []
    if ENGINE_CONFIG_PATH.exists():
        try:
            saved = json.loads(ENGINE_CONFIG_PATH.read_text(encoding="utf-8")).get("path")
            if saved:
                candidates.append(saved)
        except (OSError, ValueError):
            pass
    if os.name == "nt":
        candidates += [
            str(ROOT / "engines" / "stockfish" / name)
            for name in ("stockfish.exe", "stockfish-windows-x86-64-universal.exe", "stockfish-windows-x86-64-avx2.exe")
        ]
    else:
        candidates += [
            str(ROOT / "engines" / "stockfish" / "linux-arm64" / "stockfish"),
            "/usr/games/stockfish",
            "/usr/bin/stockfish",
        ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and (os.name == "nt" or Path(candidate).suffix.lower() != ".exe"):
            return candidate
    engine_folder = ROOT / "engines" / "stockfish"
    if engine_folder.is_dir():
        if platform.system() == "Windows":
            found = sorted(engine_folder.rglob("*.exe"))
        else:
            found = sorted(path for path in engine_folder.rglob("stockfish") if path.is_file())
        if found:
            return str(found[0])
    return shutil.which("stockfish") or shutil.which("stockfish.exe")


class ChessArmApp:
    """Three-page window. Camera and serial work stay on background threads."""

    def __init__(self, root: tk.Tk, *, terminal_only: bool = False) -> None:
        self.root = root
        self.terminal_only = terminal_only
        self.root.title("Chess Arm")
        self.root.geometry("1480x900")
        self.root.minsize(1100, 700)
        try:
            self.root.state("zoomed")
        except tk.TclError:
            pass
        apply_theme(self.root)
        self.root.bind("<F11>", self._toggle_zoom)

        self.board = chess.Board()
        self.flipped = False
        vision = load_vision_settings()
        self.vision_settings = vision
        self.arm_config = load_arm_config()
        self.arm_config["enabled"] = False

        self.skill_var = tk.IntVar(value=10)
        self.think_var = tk.IntVar(value=700)
        self.vision_port = tk.StringVar(value=str(vision["port"]))
        self.vision_baud = tk.StringVar(value=str(vision["baud"]))
        self.a1_corner = tk.StringVar(value=str(vision["a1_corner"]))
        self.files_axis = tk.StringVar(value=str(vision["files_axis"]))
        self.mirror_var = tk.BooleanVar(value=bool(vision["mirror"]))
        self.flip_var = tk.BooleanVar(value=bool(vision["flip"]))
        self.show_grid = tk.BooleanVar(value=bool(vision["show_grid"]))
        self.debug_var = tk.BooleanVar(value=bool(vision["debug_occupancy"]))
        self.verify_stockfish_var = tk.BooleanVar(value=True)
        self.rotate_var = tk.StringVar(value=str(int(vision["rotate_ccw"])))
        self.arm_enabled = tk.BooleanVar(value=True)
        self.stockfish_arm_execution_available = STOCKFISH_ARM_EXECUTION_AVAILABLE
        self.calibration_confirmed = tk.BooleanVar(value=bool(self.arm_config.get("calibration_confirmed")))
        self.jog_axis = tk.StringVar(value="CH0 base")
        self.arm_speed_dps = tk.DoubleVar(value=50.0)
        self.test_from = tk.StringVar(value="")
        self.test_to = tk.StringVar(value="")
        self.corner_options = BOARD_CORNER_OPTIONS
        self.axis_options = FILES_AXIS_OPTIONS

        self.detector = OccupancyDetector(self._detector_settings())
        self.latest_occupancy_grid: np.ndarray | None = None
        self.camera_connected = False
        self.play_active = False
        self.vision_ready = False
        self.baseline_capture_pending = False
        self.arm_connected = False
        self.arm_connecting = False
        self.arm_enable_after_connect = False
        self.arm_armed = False
        self.arm_busy = False
        self.engine_thinking = False
        self.engine_request_id = 0
        self.arm_request_id = 0
        self.jog_request_id = 0
        self.pending_arm_move: chess.Move | None = None
        self.pending_arm_terminal_command: str | None = None
        self.pending_stockfish_move: chess.Move | None = None
        self.pending_vision_proposal: tuple[object, np.ndarray, str] | None = None
        self.vision_feedback: tuple[str, str] | None = None
        self._panel_blink_ticks = 0
        self._panel_blink_visible = True
        self.pending_stockfish_position: chess.Board | None = None
        self.pending_stockfish_expected_sides: dict[str, tuple[str | None, str | None]] | None = None
        self.stockfish_verification_stage: str | None = None
        self.engine: PersistentUciEngine | None = None
        self.engine_path: str | None = None
        self.engine_name = "Stockfish"
        self.ui_events: queue.SimpleQueue = queue.SimpleQueue()
        self.arm_events: queue.SimpleQueue = queue.SimpleQueue()
        self.terminal_events: queue.SimpleQueue = queue.SimpleQueue()
        self.arm_hardware = ArmHardware(self.arm_events)
        self.capture_action: str | None = None
        self.capture_mode = "start"
        self.frames_needed = 1
        self.frames_got = 0
        self.wait_past_id = 0
        self.capture_deadline = 0.0
        self.last_shown_id = -1
        self.capture_samples: list[np.ndarray] = []
        self.capture_rejections = 0
        self.pending_vision_baseline: np.ndarray | None = None
        self._maximized = True

        self._build()
        subscribe_vision_log(self._on_vision_log)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.after(100, self._poll)
        self.root.after(200, self._check_engine)
        self.refresh_vision_ports()
        self.refresh_panel_display()
        # Let the bridge finish its independent arm startup check and torque enable first.
        self.root.after(6000, self._connect_arm_on_startup)

    def _build(self) -> None:
        shell = tk.Frame(self.root, bg=UI["bg"])
        shell.pack(fill="both", expand=True)
        header = tk.Frame(shell, bg=UI["sidebar"], height=64)
        header.pack(fill="x")
        header.pack_propagate(False)
        tk.Label(header, text="Chess Arm", bg=UI["sidebar"], fg=UI["text"], font=FONT_TITLE).pack(side="left", padx=18)
        nav = tk.Frame(header, bg=UI["sidebar"])
        nav.pack(side="left", padx=12)
        self.pages: dict[str, tk.Frame] = {}
        self.nav_buttons: dict[str, ttk.Button] = {}
        workspace = ttk.Panedwindow(shell, orient="vertical")
        workspace.pack(fill="both", expand=True, padx=12, pady=(10, 4))
        body = tk.Frame(workspace, bg=UI["bg"])
        self.play = PlayPage(body, self)
        self.vision = VisionPage(body, self)
        self.arm = ArmPage(body, self)
        self.pages = {"Play": self.play, "Vision settings": self.vision, "Arm": self.arm}
        for name in self.pages:
            button = ttk.Button(nav, text=name, command=lambda page=name: self.show_page(page))
            button.pack(side="left", padx=4)
            self.nav_buttons[name] = button
        self.disconnect_system_button = ttk.Button(
            header, text="Disconnect system", command=self.disconnect_system,
        )
        self.disconnect_system_button.pack(side="right", padx=(4, 16))
        self.connect_system_button = ttk.Button(
            header, text="Connect system", style="Accent.TButton", command=self.connect_system,
        )
        self.connect_system_button.pack(side="right", padx=4)
        self.board_view = Board2DView(self.play.board_host, self.board, self._on_board_click)
        self.board_view.pack(fill="both", expand=True)

        self.terminal = UnifiedTerminal(workspace, self.terminal_command_submit)
        self.terminal.write("System", "Unified terminal ready. Type help for command syntax.")
        workspace.add(body, weight=5)
        workspace.add(self.terminal, weight=1)

        bar = tk.Frame(shell, bg=UI["sidebar"], height=36)
        bar.pack(fill="x", padx=12, pady=(0, 6))
        bar.pack_propagate(False)
        self.engine_chip = status_chip(bar, "Engine")
        self.camera_chip = status_chip(bar, "Camera")
        self.arm_chip = status_chip(bar, "Arm")
        for chip in (self.engine_chip, self.camera_chip, self.arm_chip):
            chip.pack(side="left", padx=4, pady=4)
        self.show_page("Play")
        self._refresh_moves()
        self._refresh_connection_bar()
        for variable in (
            self.a1_corner, self.files_axis, self.mirror_var, self.flip_var,
            self.show_grid, self.debug_var, self.verify_stockfish_var, self.rotate_var,
            self.vision_port, self.vision_baud,
        ):
            variable.trace_add("write", lambda *_: self.save_vision_settings())

        if self.terminal_only:
            # Keep the complete controller and its hidden pages alive so their
            # existing log and command paths continue to feed this single view.
            self.terminal.destroy()
            self.root.title("Chess Arm - Terminal")
            self.root.state("normal")
            self.root.geometry("1100x600")
            self.root.minsize(720, 400)
            header.pack_forget()
            workspace.pack_forget()
            bar.pack_forget()
            self.terminal = UnifiedTerminal(shell, self.terminal_command_submit)
            self.terminal.pack(fill="both", expand=True, padx=10, pady=10)
            self.terminal.write("System", "Terminal-only mode ready. Arm commands: a1-->a3")

    def show_page(self, name: str) -> None:
        for page in self.pages.values():
            page.pack_forget()
        self.pages[name].pack(fill="both", expand=True)
        for key, button in self.nav_buttons.items():
            button.configure(style="Accent.TButton" if key == name else "TButton")

    def _toggle_zoom(self, _event=None) -> None:
        self._maximized = not self._maximized
        try:
            self.root.state("zoomed" if self._maximized else "normal")
        except tk.TclError:
            pass

    def _detector_settings(self) -> dict:
        return {
            "orientation": orientation_text(self.a1_corner.get(), self.files_axis.get()),
            "debug_occupancy": bool(self.debug_var.get()),
            "average_frames": int(self.vision_settings.get("average_frames") or 1),
            "calibration": self.detector.calibration if hasattr(self, "detector") else self.vision_settings.get("calibration") or {},
        }

    @staticmethod
    def _default_serial_port() -> str:
        if os.name == "nt":
            return "COM11"
        ports = serial_ports()
        return ports[0] if ports else "/dev/ttyACM0"

    def _orient(self, frame: np.ndarray) -> np.ndarray:
        try:
            turns = int(self.rotate_var.get())
        except ValueError:
            turns = 90
        return orient_camera_frame(
            frame,
            mirror=bool(self.mirror_var.get()),
            flip=bool(self.flip_var.get()),
            rotate_ccw=turns,
        )

    def save_vision_settings(self) -> None:
        if not hasattr(self, "detector"):
            return
        settings = {
            "port": self.vision_port.get().strip() or self._default_serial_port(),
            "baud": self.vision_baud.get().strip() or "460800",
            "a1_corner": self.a1_corner.get(),
            "files_axis": self.files_axis.get(),
            "show_grid": bool(self.show_grid.get()),
            "mirror": bool(self.mirror_var.get()),
            "flip": bool(self.flip_var.get()),
            "rotate_ccw": int(self.rotate_var.get() or 90),
            "debug_occupancy": bool(self.debug_var.get()),
            "verify_stockfish_moves": True,
            "average_frames": int(self.vision_settings.get("average_frames") or 1),
            "calibration": self.detector.calibration,
        }
        self.vision_settings = settings
        self.detector.update_settings(self._detector_settings())
        try:
            VISION_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
            VISION_CONFIG_PATH.write_text(json.dumps(settings, indent=2, ensure_ascii=False), encoding="utf-8")
        except OSError as exc:
            vision_log(f"Rejected: could not save vision settings ({exc})")
        self._update_occupancy_maps()

    def _on_vision_log(self, line: str) -> None:
        self.terminal_write("Vision", line)

    def terminal_write(self, source: str, line: str) -> None:
        """Queue a message for the shared terminal; widgets update on the UI thread."""
        self.terminal_events.put((source, str(line)))

    def terminal_command_submit(self, text: str) -> None:
        """Route commands entered in the shared terminal to the existing handlers."""
        command = str(text).strip()
        if not command:
            return
        self.terminal_write("Input", f"> {command}")
        lowered = command.lower()
        if lowered in ("help", "?"):
            self.terminal_write("System", "a1-->a3 = arm move · arm a1-->a3 = arm move · move e2e4 / Nf3 = game move")
            self.terminal_write("System", "Raw square-to-square commands use the arm. Use move before coordinates to update the chess game only.")
            return
        if lowered.startswith("arm "):
            self.arm_terminal_submit(command[4:].strip())
            return
        if lowered.startswith(("move ", "game ")):
            self.play_manual(command.split(None, 1)[1] if len(command.split(None, 1)) > 1 else "")
            return
        if re.fullmatch(r"[a-h][1-8]\s*-->\s*[a-h][1-8]", lowered):
            self.arm_terminal_submit(command)
            return
        self.play_manual(command)

    def _say(self, text: str) -> None:
        self.play.set_message(text)
        self.refresh_panel_display(text)

    def _handle_panel_button(self, button: str) -> None:
        if button == "REFRESH_CHECK":
            if self.pending_stockfish_move is not None:
                if self.stockfish_verification_stage == "check":
                    self.toggle_play()
                else:
                    self._say("Wait for Stockfish's move or the current check to finish.")
            elif self.pending_vision_proposal is not None:
                self._say("A Vision move is waiting for review. Press Play/Stop to accept or reject it.")
            elif self.play_active:
                self._say("Play is running. Use the Play/Stop button to stop it.")
            elif not self.vision_ready:
                self._say("Press Play/Stop first to start and calibrate the camera.")
            else:
                self.toggle_play()
            return
        if button == "PLAY_STOP":
            if self.pending_stockfish_move is not None:
                self._say("Stockfish's move is waiting for verification. Press Refresh/Check.")
            elif self.pending_vision_proposal is not None:
                self._review_pending_vision_move()
            elif self.play_active:
                self.stop_play()
            elif not self.vision_ready or self.board.turn == chess.WHITE:
                # During the human turn, PLAY is the one-button refresh and
                # legal-accept action. Before a game starts it captures the
                # initial baseline as usual.
                self.toggle_play()
            else:
                self._say("Wait for Stockfish's turn to finish, then press PLAY to detect your move.")

    def _review_pending_vision_move(self) -> None:
        proposal = self.pending_vision_proposal
        if proposal is None:
            return
        decision, warped, command = proposal
        self.pending_vision_proposal = None
        self.vision_feedback = None
        try:
            detected_move = chess.Move.from_uci(decision.move.uci())
        except (AttributeError, ValueError):
            detected_move = None
        legal_move = self._legalize(detected_move) if detected_move is not None else None
        if legal_move is None or legal_move not in self.board.legal_moves:
            self.play_active = False
            self.play.set_play_label("Refresh")
            self.vision_feedback = (command.upper(), "Illegal move  X")
            self._panel_blink_visible = True
            self._panel_blink_ticks = 0
            message = f"Vision proposed {command}; the move is illegal in this position."
            self.play.add_terminal(f"Vision> rejected {command}: illegal in the current position.")
            self.vision.set_status(message)
            self.vision.receive_move_result(command, False)
            self._say(message)
            return

        self.play_active = False
        self.play.set_play_label("Refresh")
        accepted = self.commit_human(legal_move, source_name="Vision", vision_baseline=warped)
        if accepted:
            self.vision.receive_move_result(command, True)
            return
        self.vision_feedback = (f"REJECTED {command}", "PRESS PLAY AGAIN")
        message = f"Vision move {command} was not applied. Check the game status and try again."
        self.vision.set_status(message)
        self.vision.receive_move_result(command, False)
        self._say(message)

    def refresh_panel_display(self, hint: str | None = None) -> None:
        lowered = (hint or "").lower()
        if self.pending_stockfish_move is not None and self.arm_busy:
            move = self.pending_stockfish_move
            command = f"{chess.square_name(move.from_square)}-->{chess.square_name(move.to_square)}"
            lines = (f"BLACK {command}", "ARM MOVING")
        elif self.vision_feedback is not None:
            lines = self.vision_feedback
            if lines[1] == "Illegal move  X" and not self._panel_blink_visible:
                lines = (lines[0], "Illegal move   ")
        elif "بفحص اتصال usb مع esp32" in lowered:
            lines = ("CHECKING ESP32", "USB CONNECTION")
        elif "esp32 متصل عبر usb" in lowered:
            lines = ("ESP32 CONNECTED", "CHECKING CAMERA")
        elif "esp32 متصل؛ الكاميرا جاهزة" in lowered:
            lines = ("CLICK PLAY TO", "START")
        elif any(word in lowered for word in ("لم يرد على ping", "لم تؤكد جاهزيتها", "camera not ready")):
            lines = ("CAMERA NOT READY", "CHECK UART / POWER")
        elif any(word in lowered for word in ("تعذر", "تعذّر", "timed out", "no frame", "camera request failed")):
            lines = ("CAMERA ERROR", "PRESS PLAY AGAIN")
        elif self.pending_vision_proposal is not None:
            lines = (f"VISION {self.pending_vision_proposal[2]}", "PRESS PLAY TO OK")
        elif self.pending_stockfish_move is not None:
            if self.capture_action == "verify_stockfish":
                lines = ("CHECKING BOARD", "WAITING CAMERA")
            else:
                lines = ("CLICK TO CHECK", "PRESS REFRESH")
        elif self.engine_thinking:
            lines = ("WAIT STOCKFISH", "BLACK THINKING")
        elif self.capture_action is not None:
            lines = ("WAITING CAMERA", "TAKING A FRAME")
        elif self.arm_busy:
            lines = ("ARM MOVING", "PLEASE WAIT")
        elif self.board.is_game_over():
            outcome = self.board.outcome()
            result = self.board.result() if outcome is not None else "GAME OVER"
            lines = ("GAME OVER", result)
        elif not self.vision_ready and not self.board.move_stack:
            lines = ("CLICK PLAY TO", "START")
        elif self.board.turn == chess.WHITE:
            lines = ("YOUR TURN", "PRESS PLAY")
        else:
            lines = ("WAIT STOCKFISH", "BLACK TO MOVE")
        set_panel_display(*lines)

    def _refresh_moves(self) -> None:
        scratch = chess.Board()
        lines: list[str] = []
        for index, move in enumerate(self.board.move_stack):
            san = scratch.san(move)
            scratch.push(move)
            if index % 2 == 0:
                lines.append(f"{index // 2 + 1}. {san}")
            else:
                lines[-1] += f"   {san}"
        self.play.set_moves(lines or ["(no moves yet)"])
        self.board_view.set_board(self.board)
        self._update_occupancy_maps()
        self.refresh_panel_display()

    def _expected_occupancy_grid(self, position: chess.Board | None = None) -> np.ndarray:
        grid = np.zeros((8, 8), dtype=np.uint8)
        position = position or self.board
        orientation = self.detector.orientation
        for row in range(8):
            for col in range(8):
                square = chess.parse_square(square_name_from_image_cell(row, col, orientation))
                piece = position.piece_at(square)
                if piece is not None:
                    grid[row, col] = 1 if piece.color == chess.WHITE else 2
        return grid

    def _update_occupancy_maps(self) -> None:
        if not hasattr(self, "vision") or not hasattr(self, "play"):
            return
        expected = self._expected_occupancy_grid()
        self.vision.update_occupancy_map(self.latest_occupancy_grid, expected)
        self.play.occupancy_map.update_grids(self.latest_occupancy_grid, expected)

    def _occupancy_move_candidate(self) -> VisionDecision | None:
        """Recover a move when the live 8x8 map sees it but frame deltas do not."""
        observed = self.latest_occupancy_grid
        if observed is None or observed.shape != (8, 8):
            return None
        observed = np.asarray(observed, dtype=np.uint8)
        expected = self._expected_occupancy_grid()
        baseline_frame = self.detector.baseline_frame
        if baseline_frame is None:
            return None
        before_seen = self.detector.occupancy_grid(baseline_frame)
        candidates: set[tuple[str, str]] = set()
        for move in self.board.legal_moves:
            source = chess.square_name(move.from_square)
            destination = chess.square_name(move.to_square)
            predicted_position = self.board.copy(stack=False)
            predicted_position.push(move)
            predicted = self._expected_occupancy_grid(predicted_position)
            predicted_changes = {tuple(int(v) for v in rc)
                                 for rc in np.argwhere(predicted != expected)}
            if not predicted_changes:
                continue
            # Uncertain cells (3/4) are wildcards: they neither support nor
            # veto a candidate. Confirmed mismatches still disqualify it, and
            # at least one fully confirmed agreement is required.
            veto = False
            confirmed_agreements = 0
            for row, col in predicted_changes:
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

    def _refresh_connection_bar(self) -> None:
        self.engine_chip.configure(text=f"Engine: {self.engine_name}")
        self.camera_chip.configure(text=f"Camera: {'connected' if self.camera_connected else 'off'}")
        if self.arm_busy:
            arm = "moving"
        elif self.arm_connecting:
            arm = "connecting"
        elif self.arm_connected and self.arm_armed and self.stockfish_arm_execution_available and self.arm_enabled.get():
            arm = "auto on"
        elif self.arm_connected and self.arm_armed:
            arm = "motors on"
        elif self.arm_connected:
            arm = "connected"
        else:
            arm = "off"
        self.arm_chip.configure(text=f"Arm: {arm}")
        active = self.camera_connected or self.arm_connected or self.arm_connecting
        self.disconnect_system_button.configure(state="normal" if active else "disabled")

    def _check_engine(self) -> None:
        def work() -> None:
            path = stockfish_path()
            if not path:
                self.root.after(0, lambda: self.play.set_engine("Stockfish was not found in engines/.", False))
                return
            try:
                with LocalUciEngine(path, timeout=8) as engine:
                    engine.ping()
                    name = engine.name
            except (OSError, RuntimeError, TimeoutError) as exc:
                self.root.after(0, lambda: self.play.set_engine(f"Stockfish did not answer: {exc}", False))
                return
            def apply() -> None:
                self.engine_name = name
                self.play.set_engine(f"Ready: {name}", True)
                self._refresh_connection_bar()
            self.root.after(0, apply)
        threading.Thread(target=work, daemon=True, name="ChessArm-engine-ping").start()

    def _engine_worker(self) -> PersistentUciEngine | None:
        path = stockfish_path()
        if not path:
            self._say("Stockfish was not found.")
            return None
        if self.engine is None or self.engine_path != path or not self.engine.healthy:
            if self.engine is not None:
                try:
                    self.engine.shutdown()
                except Exception:
                    pass
            self.engine = PersistentUciEngine(path, timeout=30)
            self.engine_path = path
        return self.engine

    def new_game(self) -> None:
        if self.arm_busy or self.engine_thinking:
            self._say("Wait for the arm and Stockfish to finish before starting a new game.")
            return
        if self.pending_stockfish_move is not None:
            self.play.add_terminal("Game> pending Stockfish verification cancelled by New game.")
            self._clear_pending_stockfish_move()
        self.capture_action = None
        self.play_active = False
        self.engine_request_id += 1
        self.board.reset()
        self.board_view.selected = None
        self.detector.reset_tracking()
        self.vision_ready = False
        self.pending_vision_baseline = None
        self.pending_vision_proposal = None
        self.play.set_play_label("Play")
        self.play.set_evaluation("—")
        self._refresh_moves()
        self.play.add_terminal("Game> new game started; camera baseline may need resync.")
        self._say("New game. Reset the physical board, then press Play to capture a fresh baseline.")

    def undo_turn(self) -> None:
        if self.arm_busy or self.engine_thinking or self.pending_stockfish_move is not None:
            self._say("Wait for the arm, Stockfish, and the physical move check to finish.")
            return
        if not self.board.move_stack:
            return
        self.board.pop()
        if self.board.turn == chess.BLACK and self.board.move_stack:
            self.board.pop()
        self.board_view.selected = None
        self.detector.reset_tracking()
        self._refresh_moves()
        self.play.add_terminal("Game> last turn undone; camera baseline was left unchanged.")
        self._say("Undid the last turn. Resync the camera if the physical board changed.")

    def flip_board(self) -> None:
        self.flipped = not self.flipped
        self.board_view.set_flipped(self.flipped)

    def _on_board_click(self, move: chess.Move) -> None:
        self.commit_human(move)

    def play_manual(self, text: str) -> None:
        if not re.fullmatch(r"\s*[a-h][1-8]\s*-->\s*[a-h][1-8]\s*", text, re.IGNORECASE):
            self.play.add_terminal(f"User> {text}")
        coordinates = re.fullmatch(r"\s*([a-h][1-8])\s*-->\s*([a-h][1-8])\s*", text, re.IGNORECASE)
        if coordinates:
            source, destination = (part.lower() for part in coordinates.groups())
            self.play.add_terminal(f"User> {source}-->{destination}")
            self._execute_coordinates(source, destination, source_name="User")
            return
        try:
            move = self.board.parse_san(text)
        except ValueError:
            try:
                move = chess.Move.from_uci(text.replace("-->", "").replace("-", "").strip().lower())
            except ValueError:
                self._say("Could not read that move. Use e2e4 or Nf3.")
                self.play.add_terminal("Input> Could not parse move.")
                return
        self.commit_human(move, source_name="User")

    def _execute_coordinates(self, source: str, destination: str, *, source_name: str,
                             vision_baseline: np.ndarray | None = None) -> bool:
        try:
            move = chess.Move.from_uci(source + destination)
        except ValueError:
            self.play.add_terminal(f"Game> invalid coordinates: {source}-->{destination}")
            return False
        return self.commit_human(move, source_name=source_name, vision_baseline=vision_baseline)

    def commit_human(self, move: chess.Move, *, source_name: str = "User",
                     vision_baseline: np.ndarray | None = None) -> bool:
        if self.pending_vision_proposal is not None:
            self._say("Review the pending Vision move with Play before entering another move.")
            return False
        self.vision_feedback = None
        if self.arm_busy or self.engine_thinking or self.pending_stockfish_move is not None:
            self._say("Wait for the arm or the engine to finish.")
            self.play.add_terminal(f"Game> move deferred: {source_name.lower()} or engine is busy.")
            return False
        legal = self._legalize(move)
        if legal is None or legal not in self.board.legal_moves:
            self._say("That move is not legal in the current position.")
            self.play.add_terminal(f"Game> rejected {move.uci()}: illegal in the current position.")
            return False
        self.board.push(legal)
        if vision_baseline is not None:
            self.pending_vision_baseline = vision_baseline.copy()
        self.board_view.selected = None
        self._refresh_moves()
        san = self.board.peek()
        self.play.add_terminal(f"{source_name}> applied {legal.uci()} ({san})")
        self._say(f"Played {san}.")
        if self.board.is_game_over():
            self._say(self._outcome())
            self._discard_pending_vision_baseline("Game ended before Stockfish played; the previous camera baseline was kept.")
            if self.play_active:
                self.stop_play()
            return True
        if self.board.turn == chess.BLACK:
            self._schedule_engine()
            if vision_baseline is not None and not self.engine_thinking:
                self._discard_pending_vision_baseline("Stockfish could not start; the previous vision baseline is preserved.")
        elif vision_baseline is not None:
            self._commit_pending_vision_baseline()
        return True

    def _legalize(self, move: chess.Move) -> chess.Move | None:
        if move in self.board.legal_moves:
            return move
        piece = self.board.piece_at(move.from_square)
        if piece is None or piece.piece_type != chess.PAWN:
            return None
        if chess.square_rank(move.to_square) not in (0, 7):
            return None
        promotion = move.promotion or self._ask_promotion()
        if promotion is None:
            return None
        promoted = chess.Move(move.from_square, move.to_square, promotion=promotion)
        return promoted if promoted in self.board.legal_moves else None

    def _ask_promotion(self) -> int | None:
        picked: dict[str, int | None] = {"piece": None}
        dialog = tk.Toplevel(self.root)
        dialog.title("Promotion")
        dialog.configure(bg=UI["panel"])
        dialog.transient(self.root)
        tk.Label(dialog, text="Choose the promoted piece", bg=UI["panel"], fg=UI["text"], font=FONT_BOLD).pack(padx=16, pady=(14, 8))
        row = tk.Frame(dialog, bg=UI["panel"])
        row.pack(padx=16, pady=(0, 14))
        for label, piece in (("Queen", chess.QUEEN), ("Rook", chess.ROOK), ("Bishop", chess.BISHOP), ("Knight", chess.KNIGHT)):
            ttk.Button(row, text=label, command=lambda value=piece: (picked.__setitem__("piece", value), dialog.destroy())).pack(side="left", padx=4)
        dialog.grab_set()
        self.root.wait_window(dialog)
        return picked["piece"]

    def _schedule_engine(self) -> None:
        if self.board.turn != chess.BLACK or self.board.is_game_over() or self.engine_thinking:
            return
        engine = self._engine_worker()
        if engine is None:
            return
        try:
            level = max(0, min(20, int(self.skill_var.get())))
            think = max(50, min(10000, int(self.think_var.get())))
        except (tk.TclError, ValueError):
            level, think = 10, 700
        self.engine_thinking = True
        self.engine_request_id += 1
        request_id = self.engine_request_id
        position = self.board.copy(stack=False)
        self._say("Stockfish is thinking…")
        request = engine.request_move(position, level, think)

        def wait() -> None:
            move, error = request.wait()
            self.ui_events.put(("engine", move, error, request.evaluation, request_id))

        threading.Thread(target=wait, daemon=True, name="ChessArm-engine-wait").start()

    def _finish_engine(self, move: chess.Move | None, error: str | None, evaluation: str, request_id: int) -> None:
        if request_id != self.engine_request_id:
            return
        self.engine_thinking = False
        self.play.set_evaluation(evaluation or "—")
        if error or move is None or move not in self.board.legal_moves:
            self.play.add_terminal(
                f"Stockfish> rejected reply: {error or 'no legal move returned'}; vision frame discarded."
            )
            self._discard_pending_vision_baseline(
                "Stockfish rejected its reply; detected frame discarded and previous camera baseline kept."
            )
            self._say(f"Stockfish did not return a move. {error or ''}".strip())
            if self.play_active:
                self.stop_play()
            return
        command = f"{chess.square_name(move.from_square)}-->{chess.square_name(move.to_square)}"
        self.play.add_terminal(f"Stockfish> best move {command}")
        if self.verify_stockfish_var.get():
            position_before = self.board.copy(stack=True)
            position_after = position_before.copy(stack=True)
            position_after.push(move)
            before, after = position_before.piece_map(), position_after.piece_map()
            self.pending_stockfish_move = move
            self.pending_stockfish_position = position_before
            self.pending_stockfish_expected_sides = {
                chess.square_name(square): (
                    self._piece_side_name(before.get(square)),
                    self._piece_side_name(after.get(square)),
                )
                for square in before.keys() | after.keys()
                if before.get(square) != after.get(square)
            }
            san = self.board.san(move)
            self.board.push(move)
            self._refresh_moves()
            self.stockfish_verification_stage = "check"
            stockfish_arm_active = self.stockfish_arm_execution_available and self.arm_enabled.get()
            self.play.set_play_label("Check", enabled=not stockfish_arm_active)
            self._say(f"Stockfish played {san} on the 2D board. The camera will verify it automatically after the arm returns HOME.")
            if stockfish_arm_active:
                self._execute_pending_stockfish_move()
            else:
                self.play.set_camera_status("Press Check after Stockfish's move is on the physical board")
            return
        if self.stockfish_arm_execution_available and self.arm_enabled.get():
            position = self.board.copy(stack=True)
            if self._dispatch_arm_terminal_move(command, stockfish_move=move, position=position):
                self._say(f"Stockfish chose {self.board.san(move)}. The arm terminal is executing {command}.")
                return
            self._say(f"Stockfish chose {self.board.san(move)}, but the arm is not ready. Move {command} by hand.")
        self.board.push(move)
        self._refresh_moves()
        self._discard_pending_vision_baseline(
            "Stockfish replied without camera verification; the previous baseline was kept."
        )
        self._say(f"Stockfish played {self.board.peek()}.")
        if self.board.is_game_over():
            self._say(self._outcome())
            if self.play_active:
                self.stop_play()

    def _outcome(self) -> str:
        outcome = self.board.outcome()
        if outcome is None:
            return "Game over."
        if outcome.winner is None:
            return f"Draw. {self.board.result()}"
        winner = "White" if outcome.winner == chess.WHITE else "Black"
        return f"{winner} wins. {self.board.result()}"

    def refresh_vision_ports(self) -> None:
        ports = serial_ports()
        self.vision.port.configure(values=ports)

    def connect_camera(self, *, restart: bool = False) -> bool:
        if self.camera_connected and not restart:
            return True
        if restart:
            stop_camera_reader()
            self.camera_connected = False
        port = self.vision_port.get().strip()
        if not port:
            self._say("Choose a camera port first.")
            return False
        try:
            baud = int(self.vision_baud.get())
        except ValueError:
            baud = 460800
        self.save_vision_settings()
        start_camera_reader(port, baud)
        self.camera_connected = True
        self.play.set_panel_status("Bridge connecting over the camera USB port", True)
        self.vision.set_status(f"Connecting to {port} at {baud}")
        self.play.set_camera_status(f"Connecting to {port} at {baud}")
        self._refresh_connection_bar()
        if self.pending_stockfish_move is not None:
            self.play.set_play_label("Check", enabled=self.stockfish_verification_stage != "arm_moving")
        return True

    def connect_system(self) -> None:
        """Connect camera and arm channels through the selected bridge COM port."""
        port = self.vision_port.get().strip()
        if not port:
            self._say("Choose the Game Control ESP32 COM port in Vision settings first.")
            return
        if self.arm_busy or self.capture_action:
            self._say("Wait for the active arm or camera operation to finish before reconnecting.")
            return
        self.save_vision_settings()
        camera_status = camera_snapshot()[1].lower()
        camera_retry_markers = (
            "لم يرد على ping", "لم تؤكد جاهزيتها", "تعذّر فتح", "تعذر استلام",
            "خطأ قراءة", "bridge no response", "camera no response", "camera not ready",
        )
        arm_link = getattr(self.arm_hardware.ser, "link", None)
        arm_transport_failed = self.arm_connected and (
            arm_link is None or arm_link.closed or not arm_link.serial.is_open
        )
        restart_camera = self.camera_connected and (
            arm_transport_failed or any(
                marker in camera_status for marker in camera_retry_markers
            )
        )
        self.connect_camera(restart=restart_camera)
        if arm_transport_failed:
            self.disconnect_arm()
        self.connect_arm()
        self._say(f"Connecting camera and arm through the Game Control ESP32 on {port}…")

    def _connect_arm_on_startup(self) -> None:
        """Connect and enable the arm after the bridge startup sequence has run."""
        if self.vision_port.get().strip():
            if self.arm_connected:
                if not self.arm_armed:
                    self.arm_hardware.enable(self._arm_runtime_config())
                return
            self.arm_enable_after_connect = True
            self.connect_arm()

    def disconnect_system(self) -> None:
        self.disconnect_arm()
        self.disconnect_camera()

    def toggle_play(self) -> None:
        if self.pending_stockfish_move is not None:
            if self.stockfish_verification_stage == "check":
                if not self.camera_connected and not self.connect_camera():
                    return
                self._start_stockfish_verification()
            elif self.stockfish_verification_stage == "capturing":
                self._say("Check is already running. Wait for the camera result.")
            else:
                self._say("Wait until Stockfish's move is ready to check.")
            return
        if self.pending_vision_proposal is not None:
            self._review_pending_vision_move()
            return
        if self.baseline_capture_pending and self.capture_action == "calibrate":
            self.baseline_capture_pending = False
            self.capture_action = None
            self.play.set_play_label("Refresh" if self.vision_ready else "Play")
            self.play.set_camera_status("Baseline capture stopped")
            return
        if self.play_active:
            self.stop_play()
            return
        if self.capture_action == "confirm_baseline":
            self.play.set_camera_status("Saving the board baseline after the arm move")
            return
        if self.capture_action == "calibrate":
            return
        if self.arm_busy or self.engine_thinking or self.pending_stockfish_move is not None:
            self._say("Wait for Stockfish's physical move check to finish before starting Vision play.")
            return
        if not self.camera_connected and not self.connect_camera():
            return
        if not self.vision_ready or not self.detector.calibrated:
            if self.detector.corners is not None or self.detector.calibration.get("manual_corners"):
                self.request_calibrate("start")
            else:
                self.request_manual_edges()
            return
        self.play_active = True
        self.vision_feedback = None
        self.play.set_play_label("Capturing…", enabled=False)
        self.play.set_camera_status("Capturing one frame. Press Play again after correcting the board.")
        self._begin_capture("detect", 1)

    def stop_play(self, status: str = "Play stopped") -> None:
        self.play_active = False
        self.play.set_play_label("Refresh" if self.vision_ready else "Play")
        if self.capture_action in ("detect", "calibrate"):
            self.capture_action = None
        self.play.set_camera_status(status)

    def disconnect_camera(self) -> None:
        if self.play_active:
            self.stop_play()
        if self.baseline_capture_pending:
            self.baseline_capture_pending = False
            self.play.set_play_label("Refresh" if self.vision_ready else "Play")
        self.capture_action = None
        self.pending_vision_proposal = None
        self.vision_feedback = None
        if self.pending_stockfish_move is not None:
            self.stockfish_verification_stage = "check"
            self.play.set_play_label("Check again")
        stop_camera_reader()
        self.camera_connected = False
        self.play.set_panel_status("Bridge disconnected", False)
        self.vision.set_status("Camera disconnected")
        self.play.set_camera_status("Camera disconnected")
        self._refresh_connection_bar()

    def relock_board(self) -> None:
        self.detector.reset_outline()
        vision_log("Board outline cleared. Select the four board edges manually.")

    def request_manual_edges(self) -> None:
        if self.pending_stockfish_move is not None:
            self._say("Finish the Stockfish move check before changing board calibration.")
            return
        if self.play_active:
            self.stop_play()
        if not self.camera_connected and not self.connect_camera():
            return
        self.baseline_capture_pending = False
        self.play.set_play_label("Refresh" if self.vision_ready else "Play")
        frame, _status, frame_id = camera_snapshot()
        if frame is not None:
            # Edit the image already held by the camera reader instead of
            # asking the bridge for another capture just to place the edges.
            oriented = self._orient(frame)
            self.last_shown_id = max(self.last_shown_id, frame_id)
            self.vision.show_frame(oriented)
            self.vision.set_status("Using the current camera frame · select the four board corners")
            self.vision.open_edge_selector(
                oriented.copy(),
                lambda points: self._finish_manual_edge_selection(oriented, points),
            )
            return
        self.vision.set_status("Waiting for the first camera frame for edge selection")
        self._begin_capture("select_edges", 1)

    def request_auto_edges(self) -> None:
        if self.pending_stockfish_move is not None:
            self._say("Finish the Stockfish move check before changing board calibration.")
            return
        if self.play_active:
            self.stop_play()
        if not self.camera_connected and not self.connect_camera():
            return
        self.baseline_capture_pending = False
        self.play.set_play_label("Refresh" if self.vision_ready else "Play")
        self.vision.set_status("Capturing one frame for automatic board detection")
        self._begin_capture("auto_edges", 1)

    def request_calibrate(self, mode: str) -> None:
        if self.pending_stockfish_move is not None:
            self._say("Finish the Stockfish move check before changing board calibration.")
            return
        if self.play_active:
            self.stop_play()
        self.capture_mode = mode
        if not self.camera_connected:
            self.baseline_capture_pending = False
            self.play.set_play_label("Refresh" if self.vision_ready else "Play")
            self._begin_capture("calibrate", 1)
            return
        self.baseline_capture_pending = True
        self.play.set_play_label("Stop")
        self.play.set_camera_status("Capturing the starting frame and board outline")
        self._begin_capture("calibrate", 1)

    def request_resync(self) -> None:
        if self.pending_stockfish_move is not None:
            self._say("Finish the Stockfish move check before resyncing the board.")
            return
        self._begin_capture("resync", 1)

    def _execute_pending_stockfish_move(self) -> None:
        move = self.pending_stockfish_move
        if move is None:
            return
        if self.stockfish_arm_execution_available and self.arm_enabled.get():
            position = self.pending_stockfish_position or self.board
            command = f"{chess.square_name(move.from_square)}-->{chess.square_name(move.to_square)}"
            if self._dispatch_arm_terminal_move(command, stockfish_move=move, position=position):
                self.stockfish_verification_stage = "arm_moving"
                self._say(f"Stockfish chose {position.san(move)}. The arm terminal is executing {command}; the camera can verify it after.")
                return
        self.stockfish_verification_stage = "check"
        position = self.pending_stockfish_position or self.board
        self._say(f"Play Stockfish's move {position.san(move)} on the physical board; checking it visually.")
        self.play.set_play_label("Check")
        self.play.set_camera_status("Press Check after Stockfish's move is on the physical board")

    def _start_stockfish_verification(self) -> None:
        if self.pending_stockfish_move is None or self.stockfish_verification_stage != "check":
            return
        if not self.camera_connected:
            self.play.set_play_label("Check")
            self.play.set_camera_status("Arm returned HOME. Connect the camera, then press Check.")
            self._say("Arm finished and returned HOME. Connect the camera, then press Check to verify the move.")
            return
        self.stockfish_verification_stage = "capturing"
        self.play.set_play_label("Checking…", enabled=False)
        self.play.set_camera_status("Arm returned HOME; checking Stockfish's move with the camera.")
        self._begin_capture("verify_stockfish", 3)

    def _clear_pending_stockfish_move(self) -> None:
        self.pending_stockfish_move = None
        self.pending_stockfish_position = None
        self.pending_stockfish_expected_sides = None
        self.stockfish_verification_stage = None
        if self.capture_action == "verify_stockfish":
            self.capture_action = None
            self.capture_samples.clear()
            self.frames_got = 0

    def _stockfish_check_ready(self, message: str) -> None:
        """Return a failed/aborted verification attempt to a retryable state."""
        self.capture_action = None
        self.capture_samples.clear()
        self.frames_got = 0
        self.play_active = False
        if self.pending_stockfish_move is not None:
            self.stockfish_verification_stage = "check"
            self.play.set_play_label("Check again")
        else:
            self.stockfish_verification_stage = None
            self.play.set_play_label("Refresh" if self.vision_ready else "Play")
        self.vision.set_status(message)
        self.play.set_camera_status(message)
        self._say(message)

    def _verify_stockfish_frame(self, frame: np.ndarray) -> None:
        move = self.pending_stockfish_move
        # The analyzed White-move frame stays staged until Stockfish's
        # physical reply is verified. Use it as the comparison reference
        # without promoting it to the active baseline yet.
        baseline = self.pending_vision_baseline
        if baseline is None:
            baseline = self.detector.baseline_frame
        expected_sides = self.pending_stockfish_expected_sides
        if move is None:
            self._stockfish_check_ready("No Stockfish move is waiting for verification.")
            return
        if expected_sides is None or baseline is None:
            self._stockfish_check_ready(
                "Cannot verify Stockfish's move because the camera baseline is missing. Start a new game after resetting the physical board."
            )
            vision_log("Rejected: Stockfish verification has no expected transition or camera baseline")
            return
        squares = (chess.square_name(move.from_square), chess.square_name(move.to_square))
        expected_visible = {
            square
            for square, (old_side, new_side) in expected_sides.items()
            if old_side != new_side
        }
        moving_piece = (self.pending_stockfish_position or self.board).piece_at(move.from_square)
        allow_black_ambiguity = moving_piece is not None and moving_piece.color == chess.BLACK
        samples = self.capture_samples or [frame]
        checks: list[tuple[np.ndarray, set[str], bool]] = []
        occupancy_checks = 0
        for sample in samples:
            observed = self.detector.materially_changed_squares(baseline, sample)
            occupancy_confirmed = self.detector.confirms_occupancy_transition(
                baseline, sample, expected_sides,
            )
            occupancy_checks += int(occupancy_confirmed)
            confirmed = occupancy_confirmed or self.detector.confirms_move_transition(
                baseline, sample, expected_sides, squares,
                allow_black_side_ambiguity=allow_black_ambiguity,
            )
            checks.append((sample, observed, confirmed))
        required_votes = len(checks) // 2 + 1
        confirmed_checks = [check for check in checks if check[2]]
        observed_visible = set().union(*(check[1] for check in checks)) if checks else set()
        if len(confirmed_checks) >= required_votes:
            if occupancy_checks >= required_votes:
                vision_log("Stockfish move confirmed by Occupancy 8x8; unrelated square changes were ignored")
            if self.pending_vision_baseline is not None:
                accepted_frame = self.detector.compose_move_scoped_frame(
                    baseline, confirmed_checks[-1][0], expected_visible
                )
            else:
                # Typed/manual moves have no staged post-human frame; use the
                # verified camera frame so those earlier board changes are
                # included in the next baseline.
                accepted_frame = confirmed_checks[-1][0]
            if not self.detector.commit_baseline(accepted_frame):
                self._stockfish_check_ready("The move matched, but the frame could not be saved as the new baseline. Press Check again.")
                return
            self._clear_pending_stockfish_move()
            self.capture_samples.clear()
            self.pending_vision_baseline = None
            self.latest_occupancy_grid = self.detector.occupancy_grid(accepted_frame).copy()
            self._refresh_moves()
            san = self.board.peek()
            self._say(f"Verified visually: Stockfish's {san} was completed. This frame is saved as the baseline for the next move.")
            self.play.set_play_label("Refresh")
            self.play.set_camera_status("Verified and saved as the new baseline. Press Refresh for the next move.")
            if self.board.is_game_over():
                self._say(self._outcome())
            return
        expected_text = ", ".join(sorted(expected_visible)) or "none"
        # Ignore changes outside Stockfish's expected move squares. They are
        # neither required for confirmation nor reported as move evidence.
        observed_in_scope = observed_visible & expected_visible
        observed_text = ", ".join(sorted(observed_in_scope)) or "none"
        message = (
            f"Stockfish move {move.uci()} not confirmed. Expected changed squares: {expected_text}; "
            f"camera saw: {observed_text}; occupancy confirmed {len(confirmed_checks)}/{len(checks)} frames. "
            "Correct the physical board, then press Check again."
        )
        vision_log(f"Rejected Stockfish verification: expected [{expected_text}], observed [{observed_text}]")
        self._stockfish_check_ready(message)

    def _begin_capture(self, action: str, frames: int) -> None:
        if not self.camera_connected:
            if action == "verify_stockfish":
                self.stockfish_verification_stage = "check"
                self.play.set_play_label("Check again")
            self._say("Start Play to connect to the saved camera, or connect it from Vision settings.")
            vision_log("Rejected: camera is not connected")
            if action == "confirm_baseline":
                self._discard_pending_vision_baseline("Camera disconnected; the previous baseline was preserved.")
            return
        _frame, _status, frame_id = camera_snapshot()
        self.capture_action = action
        if action == "verify_stockfish":
            self.stockfish_verification_stage = "capturing"
        self.vision_feedback = None
        self.frames_needed = max(1, frames)
        self.frames_got = 0
        self.capture_samples.clear()
        self.capture_rejections = 0
        self.wait_past_id = frame_id
        self.capture_deadline = self._now() + 70.0
        self.detector.clear_frames()
        self.detector.update_settings(self._detector_settings())
        self.vision.set_status("Waiting for a clear frame…")
        self.play.set_camera_status("Waiting for a clear frame…")
        request_camera_frame(replace_pending=True)

    @staticmethod
    def _now() -> float:
        import time
        return time.monotonic()

    def _consume_frame(self, frame: np.ndarray, frame_id: int) -> None:
        oriented = self._orient(frame)
        action = self.capture_action
        if action == "select_edges":
            self.capture_action = None
            self.vision.show_frame(oriented)
            self.latest_occupancy_grid = None
            self._update_occupancy_maps()
            self.vision.set_status("Select the four board corners")
            self.vision.open_edge_selector(
                oriented.copy(),
                lambda points: self._finish_manual_edge_selection(oriented, points),
            )
            return
        if action == "auto_edges":
            self.capture_action = None
            self.vision.show_frame(oriented)
            self.latest_occupancy_grid = None
            self._update_occupancy_maps()
            try:
                points = detect_board(oriented)
            except (ValueError, cv2.error) as exc:
                points = None
                reason = str(exc)
            else:
                reason = "board boundary not found"
            if points is None:
                message = f"Automatic edge detection failed ({reason}). Try Select edges manually."
                self.vision.set_status(message)
                self.play.set_camera_status(message)
                vision_log(f"Rejected: automatic edge detection failed ({reason})")
                self._say(message)
                return
            try:
                self._finish_manual_edge_selection(oriented, points)
            except (ValueError, cv2.error) as exc:
                message = f"Automatic edge detection found invalid corners: {exc}"
                self.vision.set_status(message)
                self.play.set_camera_status(message)
                vision_log(f"Rejected: {message}")
                self._say(message)
            return
        warped = self.detector.warp(oriented)
        overlay = draw_board_overlay(oriented, self.detector.corners, show_grid=bool(self.show_grid.get()))
        self.vision.show_frame(overlay)
        self.latest_occupancy_grid = self.detector.occupancy_grid(warped) if warped is not None else None
        self._update_occupancy_maps()
        # Keep the camera preview and board outline on Vision settings.
        if action is None:
            return
        if warped is None:
            self._reject_capture_frame(frame_id, "board not found")
            return
        baseline_reference = self.detector.baseline_frame
        quality_ok, quality_reason = self.detector.inspect_quality(warped, baseline_reference)
        if not quality_ok:
            self._reject_capture_frame(frame_id, quality_reason)
            return
        self.capture_samples.append(warped.copy())
        self.detector.push_warped(warped)
        self.frames_got += 1
        if self.frames_got < self.frames_needed:
            self.wait_past_id = frame_id
            self.capture_deadline = self._now() + 70.0
            status = f"Clear frame {self.frames_got}/{self.frames_needed}"
            self.vision.set_status(status)
            self.play.set_camera_status(status)
            request_camera_frame(replace_pending=True)
            return
        self.capture_action = None
        # A single clear warped frame is analyzed and shown. A blurred frame
        # is rejected above and triggers a fresh capture.
        composite = self.capture_samples[0]
        final_ok, final_reason = self.detector.inspect_quality(composite, baseline_reference)
        if not final_ok:
            self.capture_samples.clear()
            self.frames_got = 0
            self.capture_action = action
            self._reject_capture_frame(frame_id, final_reason)
            return
        self.detector.push_warped(composite)
        analysis_status = "Analyzing captured frame"
        self.play.set_camera_status(analysis_status)
        self.vision.set_status(analysis_status)
        self._finish_capture(action, composite)

    def _finish_manual_edge_selection(self, oriented: np.ndarray, points: np.ndarray) -> None:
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
            # Keep valid manual geometry even if the current frame cannot be
            # trusted as a baseline. Play will capture a fresh, sharper frame.
            self.save_vision_settings()
            self.baseline_capture_pending = False
            self.vision_ready = False
            self.play_active = False
            self.play.set_play_label("Play")
            self.vision.show_frame(draw_board_overlay(oriented, self.detector.corners, show_grid=bool(self.show_grid.get())))
            self.latest_occupancy_grid = None
            self._update_occupancy_maps()
            message = f"Board corners saved, but this frame cannot be the baseline ({quality_reason}). Refocus the camera, then press Play."
            self.vision.set_status(message)
            self.play.set_camera_status(message)
            vision_log(f"Manual board corners saved; baseline capture still needed ({quality_reason}).")
            self._say(message)
            return

        try:
            self.detector.calibrate_warped(warped, "start")
        except ValueError as exc:
            self.detector.corners = previous_corners
            self.detector.calibration = previous_calibration
            raise ValueError(str(exc)) from exc
        self.save_vision_settings()
        self.baseline_capture_pending = False
        self.vision_ready = True
        self.play.set_play_label("Refresh")
        self.vision.show_frame(draw_board_overlay(oriented, self.detector.corners, show_grid=bool(self.show_grid.get())))
        self.latest_occupancy_grid = self.detector.occupancy_grid(warped).copy()
        self._update_occupancy_maps()
        self.vision.set_status("Manual board edges saved; start frame is the baseline")
        self.play.set_camera_status("Baseline ready. Press Refresh to search for a move.")
        vision_log("Manual board corners saved; no automatic edge detection is used.")
        self._say("Board edges saved. Press Refresh when you want to search for a move.")

    def _reject_capture_frame(self, frame_id: int, reason: str) -> None:
        self.capture_rejections += 1
        message = f"Frame rejected ({reason}); previous baseline kept."
        vision_log(f"Rejected: {reason}")
        self.vision.set_status(message)
        self.play.set_camera_status(message)
        if self.capture_action == "verify_stockfish":
            self.capture_rejections = 0
            self._stockfish_check_ready(f"Frame was unclear ({reason}). Fix the camera or board, then press Check again.")
            return
        action = self.capture_action
        self.capture_action = None
        self.capture_samples.clear()
        self.play_active = False
        if action == "confirm_baseline":
            self._discard_pending_vision_baseline(
                "Post-engine frame was unclear; the previous accepted baseline was preserved."
            )
            return
        if action == "calibrate":
            self.baseline_capture_pending = False
        self.play.set_play_label("Refresh" if self.vision_ready else "Play")
        self._say("Frame was unclear; the baseline was kept. Adjust the board or camera, then press Play again.")

    def _finish_capture(self, action: str, warped: np.ndarray) -> None:
        if action == "preview":
            self.vision.set_status("Preview updated")
            return
        if action == "verify_stockfish":
            try:
                self._verify_stockfish_frame(warped)
            except Exception as exc:
                vision_log(f"Rejected: Stockfish verification error ({exc})")
                self._stockfish_check_ready(
                    f"Stockfish verification failed unexpectedly ({exc}). Correct the board if needed, then press Check again."
                )
            return
        if action == "confirm_baseline":
            if not self.detector.commit_baseline(warped):
                self._discard_pending_vision_baseline(
                    "Post-engine frame failed quality validation; previous baseline preserved."
                )
                if self.play_active:
                    self.stop_play()
                return
            self.pending_vision_baseline = None
            message = "Post-engine frame accepted as the new comparison baseline."
            self.vision.set_status(message)
            self.play.set_camera_status(message)
            if self.play_active:
                self.stop_play(message)
            return
        if action == "calibrate":
            try:
                self.detector.calibrate_warped(warped, self.capture_mode)
            except ValueError as exc:
                vision_log(f"Rejected: {exc}")
                self.vision.set_status(str(exc))
                self.baseline_capture_pending = False
                self.play_active = False
                self.play.set_play_label("Refresh" if self.vision_ready else "Play")
                return
            self.save_vision_settings()
            self.baseline_capture_pending = False
            self.vision_ready = True
            self.play_active = False
            self.play.set_play_label("Refresh")
            self.vision.set_status("Start frame saved as the baseline")
            self.play.set_camera_status("Baseline ready. Press Refresh to search for a move.")
            self._say("Starting frame saved. Press Refresh when you want to search for a move.")
            return
        if action == "resync":
            decision = self.detector.resync()
            self.vision.set_status(decision.message)
            self._say(decision.message)
            return
        decision = self.detector.decide()
        occupancy_candidate = self._occupancy_move_candidate()
        if occupancy_candidate is not None and (
            decision.kind != "move" or decision.move is None
            or decision.move.uci() != occupancy_candidate.move.uci()
        ):
            decision = occupancy_candidate
            vision_log(
                f"Recovered move candidate from occupancy map: {decision.move.command}"
            )
        self.vision.set_status(decision.message)
        if decision.kind == "move" and decision.move is not None:
            command = decision.move.command
            self.pending_vision_proposal = (decision, warped.copy(), command)
            # Keep the candidate out of the baseline buffer, then immediately
            # legal-check and apply it. A human move no longer needs a second
            # Play/OK press after detection.
            self.detector.clear_frames()
            self.play_active = False
            self.vision_feedback = None
            vision_log(f"Detected move; checking legality immediately: {command}")
            self._review_pending_vision_move()
            return
        if decision.kind in ("move", "ambiguous"):
            # Raw visual coordinates are provisional. Keep the baseline and
            # avoid logging them as commands until a legal board move is found.
            self.vision.set_status("Visual changes do not match a legal move; waiting for correction.")
        # A frame with no accepted move is comparison-only. Discard it so a
        # later resync cannot silently promote it to the new baseline.
        self.detector.clear_frames()
        self.play_active = False
        self.play.set_play_label("Refresh" if self.vision_ready else "Play")
        self.play.add_terminal("No legal move matched; board and camera baseline remain unchanged.")
        self._say("No legal move detected in this frame. Correct the physical move, then press Play / Refresh again.")

    @staticmethod
    def _piece_side_name(piece: chess.Piece | None) -> str | None:
        if piece is None:
            return None
        return "أبيض" if piece.color == chess.WHITE else "أسود"

    def _commit_pending_vision_baseline(self) -> None:
        if self.pending_vision_baseline is None:
            return
        if not self.detector.commit_baseline(self.pending_vision_baseline):
            self._discard_pending_vision_baseline(
                "Analyzed frame failed baseline quality validation; previous baseline preserved."
            )
            if self.play_active:
                self.stop_play()
            return
        self.pending_vision_baseline = None
        message = "Accepted analyzed frame saved after Stockfish completed its reply."
        self.vision.set_status(message)
        self.play.set_camera_status(message)

    def _discard_pending_vision_baseline(self, message: str) -> None:
        if self.pending_vision_baseline is None:
            return
        self.pending_vision_baseline = None
        self.vision.set_status(message)
        self.play.set_camera_status(message)

    def _arm_runtime_config(self) -> dict:
        config = json.loads(json.dumps(self.arm_config))
        config["port"] = self.vision_port.get().strip() or config.get("port")
        config["calibration_confirmed"] = bool(self.calibration_confirmed.get())
        config["enabled"] = bool(self.arm_enabled.get())
        config["move_speed_dps"] = float(self.arm_speed_dps.get())
        return config

    def set_arm_axis(self, channel: int, angle: float) -> None:
        if self.arm_busy:
            self.arm.set_status("انتظر انتهاء الحركة الحالية قبل تحريك المفاصل يدويًا.")
            return
        if not self.arm_connected or not self.arm_armed:
            self.arm.set_status("اتصل بالذراع وشغّل المحركات لتحريك المفاصل.")
            return
        self.arm_request_id += 1
        self.arm_hardware.set_axis(channel, angle, self._arm_runtime_config(), self.arm_request_id)

    def move_arm_pose(self, angles: list[float], label: str) -> None:
        if self.arm_busy:
            self.arm.set_status("انتظر انتهاء الحركة الحالية قبل تغيير الوضع.")
            return
        if not self.arm_connected or not self.arm_armed:
            self.arm.set_status("اتصل بالذراع وشغّل المحركات لتنفيذ الوضع.")
            return
        self.arm_request_id += 1
        self.arm_hardware.set_pose(angles, self._arm_runtime_config(), self.arm_request_id, label)

    def save_arm_geometry(self) -> None:
        try:
            for key, variable in self.arm.fields.items():
                self.arm_config[key] = float(variable.get().strip().replace(",", "."))
        except ValueError:
            messagebox.showerror("Arm geometry", "Every geometry field needs a number.")
            return
        self.arm_config["port"] = self.vision_port.get().strip() or self._default_serial_port()
        self.arm_config["calibration_confirmed"] = bool(self.calibration_confirmed.get())
        self.arm_config["enabled"] = False
        try:
            save_arm_config(self.arm_config)
        except OSError as exc:
            messagebox.showerror("Arm geometry", f"Could not save config/arm.json.\n{exc}")
            return
        self.arm._draw_pose()
        self.arm.workspace_status.set(self.arm._workspace_summary())
        self.arm.set_status("Stockfish moves are routed to the arm when it is connected and the motors are enabled.")

    def connect_arm(self) -> bool:
        # Camera and arm share the single USB link on the Game Control ESP32.
        port = self.vision_port.get().strip()
        if not port:
            self.arm.set_status("Choose the Game Control ESP32 port in Vision settings first.")
            return False
        if self.arm_connected or self.arm_connecting:
            return True
        self.arm_config["port"] = port
        self.arm_connecting = True
        self.arm.set_status(f"Connecting to the arm through Game Control on {port}…")
        self.arm_hardware.connect(port, self._arm_runtime_config())
        self._refresh_connection_bar()
        return True

    def disconnect_arm(self) -> None:
        self.arm_enable_after_connect = False
        self.arm_hardware.stop()
        if self.arm_armed:
            self.arm_hardware.disable()
        self.arm_hardware.disconnect()
        # Update synchronously so an immediate Connect system click can queue
        # a fresh connection behind the disconnect operation.
        self.arm_connected = False
        self.arm_connecting = False
        self.arm_armed = False
        self.arm.set_motor_label(False)
        self._refresh_connection_bar()

    def stop_arm(self) -> None:
        self.arm_hardware.stop()
        self.arm.set_status("Stop sent.")

    def toggle_arm_motors(self) -> None:
        if self.arm_armed:
            self.arm_hardware.disable()
            return
        if not self.arm_connected:
            self.arm_enable_after_connect = True
            if not self.connect_arm():
                self.arm_enable_after_connect = False
                return
            self.arm.motor_button.configure(text="Connecting…")
            self.arm.set_status("Connecting to the arm; motors will turn on as soon as it responds.")
            return
        self.arm_hardware.enable(self._arm_runtime_config())

    def toggle_arm_execution(self) -> None:
        self.arm_enabled.set(True)
        self._say("Stockfish-to-arm routing is always ON. The arm connection and motors must be active.")
        self._refresh_connection_bar()

    def arm_terminal_submit(self, text: str) -> None:
        """Parse an Arm terminal move and send it to the shared arm worker."""
        command = str(text).strip().lower()
        match = re.fullmatch(r"([a-h][1-8])\s*-->\s*([a-h][1-8])", command)
        if not match:
            self.arm.add_terminal(f"ERROR Invalid command: {text.strip()} · use a1-->a3")
            return
        normalized = f"{match.group(1)}-->{match.group(2)}"
        self._dispatch_arm_terminal_move(normalized)

    def _dispatch_arm_terminal_move(
        self, command: str, *, stockfish_move: chess.Move | None = None,
        position: chess.Board | None = None,
    ) -> bool:
        match = re.fullmatch(r"([a-h][1-8])-->([a-h][1-8])", command)
        if not match:
            self.arm.add_terminal(f"ERROR Invalid command: {command} · use a1-->a3")
            return False
        source, destination = match.groups()
        if source == destination:
            self.arm.add_terminal("ERROR Choose two different squares.")
            return False
        if self.arm_busy:
            self.arm.add_terminal("ERROR Arm is busy; wait for the current move to finish.")
            return False
        if not self.arm_connected or not self.arm_armed:
            self.arm.add_terminal("ERROR Connect the arm and enable motors first.")
            self.arm.set_status("Arm command is waiting for an active connection and enabled motors.")
            return False

        self.arm_request_id += 1
        self.arm_busy = True
        self.pending_arm_move = stockfish_move
        self.pending_arm_terminal_command = command
        self._refresh_connection_bar()
        config = self._arm_runtime_config()
        # Terminal moves are explicit manual commands; geometry and channel limits remain checked.
        config["calibration_confirmed"] = True
        if stockfish_move is not None:
            if position is None:
                position = self.board.copy(stack=True)
            self.arm.add_terminal(f"Stockfish> best move {command}")
            self.arm_hardware.move(position, stockfish_move, config, 0, self.arm_request_id)
        else:
            self.arm.add_terminal(f"> {command}")
            self.arm_hardware.move_squares(source, destination, config, self.arm_request_id)
        self.arm.set_status(f"Executing {command}…")
        return True

    def test_square_move(self) -> None:
        source = self.test_from.get().strip().lower()
        destination = self.test_to.get().strip().lower()
        try:
            chess.parse_square(source)
            chess.parse_square(destination)
        except ValueError:
            messagebox.showerror("Arm test", "Use square names such as e2 and e4.")
            return
        if not self.arm_connected or not self.arm_armed:
            self.arm.set_status("Connect the arm and enable the motors before a test move.")
            return
        if not messagebox.askyesno("Arm test", f"Move a piece from {source} to {destination}?"):
            return
        self.arm_request_id += 1
        self.arm_busy = True
        self.pending_arm_move = None
        self._refresh_connection_bar()
        config = self._arm_runtime_config()
        # A deliberate manual test is available before the main chess app's
        # automatic-play approval is checked; geometry and servo limits still apply.
        config["calibration_confirmed"] = True
        self.arm_hardware.move_squares(source, destination, config, self.arm_request_id)

    def jog_arm(self, direction: int) -> None:
        if not self.arm_connected or not self.arm_armed:
            self.arm.set_jog("Connect the arm and enable the motors first.")
            return
        try:
            channel = int(self.jog_axis.get().split()[0].replace("CH", ""))
        except (ValueError, IndexError):
            return
        if not messagebox.askyesno("Jog", f"Move {self.jog_axis.get()} by {direction * 2}° at 5°/s?"):
            return
        self.jog_request_id += 1
        self.arm_hardware.jog_axis(channel, direction, self._arm_runtime_config(), self.jog_request_id, step=2.0)

    def dry_run_arm(self) -> None:
        config = self._arm_runtime_config()
        config["calibration_confirmed"] = True
        try:
            planner = ArmPlanner(config)
            sample = chess.Board()
            sample.push_uci("e2e4")
            quiet = [move for move in sample.legal_moves if not sample.is_capture(move)]
            passed = 0
            failed = ""
            for move in quiet:
                try:
                    planner.plan_move(sample, move, 0)
                    passed += 1
                except (ArmPlanningError, ValueError, TypeError) as exc:
                    failed = f"{sample.san(move)}: {exc}"
                    break
        except (ArmPlanningError, ValueError, TypeError) as exc:
            messagebox.showwarning("Dry run", str(exc))
            return
        if failed:
            messagebox.showwarning("Dry run", f"{passed} quiet replies planned, then {failed}\nNo command was sent.")
        else:
            messagebox.showinfo("Dry run", f"All {passed} sample quiet replies have a path. No command was sent.")

    def _handle_arm_event(self, event) -> None:
        kind = event[0]
        if kind == "arm_connected":
            _kind, connected, port, message = event[:4]
            armed_on_connect = bool(event[4]) if len(event) > 4 else False
            self.arm_connected = bool(connected)
            self.arm_connecting = False
            self.arm_armed = armed_on_connect if connected else False
            self.arm_busy = False
            if connected:
                self.arm_config["port"] = port
            else:
                self.arm_enable_after_connect = False
            self.arm.set_status(str(message))
            self.arm.set_motor_label(self.arm_armed)
            self.play.add_terminal(f"Arm> {'connected' if connected else 'disconnected'}: {message}")
            if not connected and "فصل لوحة الذراع" not in str(message):
                self._say(f"Arm connection failed: {message}")
            if connected and self.arm_enable_after_connect and not self.arm_armed:
                self.arm_enable_after_connect = False
                self.arm.motor_button.configure(text="Enabling motors…")
                self.arm.set_status("Arm connected; enabling motors…")
                self.arm_hardware.enable(self._arm_runtime_config())
        elif kind == "arm_armed":
            _kind, armed, message = event
            self.arm_armed = bool(armed)
            self.arm.set_status(str(message))
            self.arm.set_motor_label(self.arm_armed)
        elif kind == "arm_jog_done":
            _kind, request_id, _channel, angle, error = event
            if request_id != self.jog_request_id:
                return
            self.arm.set_jog(str(error) if error else f"Sent {float(angle):.1f}°. There is no position sensor.")
        elif kind in ("arm_axis_set", "arm_pose_done"):
            error = event[-1]
            if error:
                self.arm.set_status(f"تعذر تنفيذ التحكم اليدوي: {error}")
            elif kind == "arm_pose_done":
                self.arm.set_status(f"اكتمل وضع {event[2]}.")
            else:
                self.arm.set_status(f"تم إرسال CH{event[2]} إلى {float(event[3]):.1f}°.")
        elif kind == "arm_move_done":
            _kind, request_id, uci, _capture, error, _uncertain = event
            if request_id != self.arm_request_id:
                return
            move = self.pending_arm_move
            terminal_command = self.pending_arm_terminal_command
            self.pending_arm_move = None
            self.pending_arm_terminal_command = None
            self.arm_busy = False
            if terminal_command:
                result_label = "ERROR" if error else "DONE"
                self.arm.add_terminal(f"{result_label} {terminal_command}" + (f": {error}" if error else ""))
            if error:
                if self.pending_stockfish_move is not None and move == self.pending_stockfish_move:
                    self.stockfish_verification_stage = "check"
                    self.play.set_play_label("Check")
                    self.arm.set_status(f"Arm move needs correction: {error}")
                    self._say("The 2D move is in place. Correct the physical board by hand; the camera will verify it.")
                    if not self.camera_connected:
                        self.play.set_camera_status("Connect the camera to verify Stockfish's move")
                    self._refresh_connection_bar()
                    return
                if terminal_command and move is None:
                    self.arm.set_status(f"Terminal command failed: {error}")
                    self._say(f"Arm terminal could not execute {terminal_command}: {error}")
                else:
                    self._discard_pending_vision_baseline("Arm move failed; the previous camera baseline was preserved.")
                    self.arm.set_status(f"Move failed: {error}")
                    self._say(f"The arm did not finish {uci}. The game was not updated. {error}")
                if self.play_active:
                    self.stop_play()
            elif move is not None and self.pending_stockfish_move == move:
                self.stockfish_verification_stage = "check"
                if self.camera_connected:
                    self.play.set_play_label("Checking…", enabled=False)
                    self.play.set_camera_status("Arm returned HOME. Camera check starts shortly…")
                    self.root.after(600, self._start_stockfish_verification)
                else:
                    self.play.set_play_label("Check")
                    self.play.set_camera_status("Arm returned HOME. Connect the camera, then press Check.")
                    self._say("Arm finished and returned HOME. Connect the camera, then press Check to verify the move.")
                self._refresh_connection_bar()
                return
            elif move is not None and move in self.board.legal_moves:
                self.board.push(move)
                self._refresh_moves()
                self._say(f"Stockfish played {self.board.peek()} and the arm moved the piece.")
                if self.pending_vision_baseline is not None:
                    if self.camera_connected:
                        self._begin_capture("confirm_baseline", 1)
                    else:
                        self._discard_pending_vision_baseline(
                            "Arm completed, but camera is disconnected; the prior baseline was preserved."
                        )
                if self.board.is_game_over():
                    self._say(self._outcome())
                    if self.play_active:
                        self.stop_play()
            else:
                if terminal_command:
                    self.arm.set_status(f"Terminal command finished: {terminal_command}")
                    self._say(f"Arm terminal completed {terminal_command}.")
                else:
                    self.arm.set_status(f"Test move finished: {uci}")
                    self._say(f"Arm test finished ({uci}).")
        elif kind in ("arm_configured", "arm_progress"):
            self.arm.set_status(" ".join(str(part) for part in event[1:]))
        self._refresh_connection_bar()

    def _poll(self) -> None:
        try:
            self._poll_once()
        except Exception as exc:
            vision_log(f"Rejected: interface error ({exc})")
        if self.vision_feedback is not None and self.vision_feedback[1] == "Illegal move  X":
            self._panel_blink_ticks += 1
            if self._panel_blink_ticks >= 5:
                self._panel_blink_ticks = 0
                self._panel_blink_visible = not self._panel_blink_visible
                self.refresh_panel_display()
        try:
            if self.root.winfo_exists():
                self.root.after(100, self._poll)
        except tk.TclError:
            pass

    def _poll_once(self) -> None:
        try:
            while True:
                source, line = self.terminal_events.get_nowait()
                self.terminal.write(source, line)
        except queue.Empty:
            pass
        try:
            while True:
                button = panel_button_events.get_nowait()
                vision_log(f"Physical button received: {button}")
                self.play.add_terminal(f"Panel> {button}")
                self._handle_panel_button(button)
        except queue.Empty:
            pass
        try:
            while True:
                vision_log(f"Bridge: {panel_debug_events.get_nowait()}")
        except queue.Empty:
            pass
        try:
            while True:
                self._handle_arm_event(self.arm_events.get_nowait())
        except queue.Empty:
            pass
        try:
            while True:
                kind, move, error, evaluation, request_id = self.ui_events.get_nowait()
                if kind == "engine":
                    self._finish_engine(move, error, evaluation, request_id)
        except queue.Empty:
            pass
        frame, status, frame_id = camera_snapshot()
        waiting = bool(self.camera_connected and self.capture_action)
        if waiting and frame is not None and frame_id != self.last_shown_id and frame_id > self.wait_past_id:
            self.last_shown_id = frame_id
            self.play.set_camera_status(status)
            action = self.capture_action
            try:
                self._consume_frame(frame, frame_id)
            except Exception as exc:
                vision_log(f"Rejected: frame processing error ({exc})")
                if action == "verify_stockfish":
                    self._stockfish_check_ready(
                        f"Could not process the check frame ({exc}). Fix the issue, then press Check again."
                    )
                else:
                    raise
        elif waiting and status.startswith(("فشل فحص جاهزية الكاميرا", "الـBridge لم يرد", "الكاميرا لم تؤكد جاهزيتها", "تعذر استلام", "تعذّر فتح", "خطأ قراءة")):
            action = self.capture_action
            self.capture_action = None
            self.vision.set_status(status)
            self.play.set_camera_status(status)
            vision_log(f"Camera request failed: {status}")
            if action == "verify_stockfish":
                self._stockfish_check_ready(f"Camera request failed: {status}. Reconnect or fix the camera, then press Check again.")
            elif action == "confirm_baseline":
                self._discard_pending_vision_baseline("Camera request failed; previous baseline preserved.")
            elif action == "calibrate" and self.baseline_capture_pending:
                self.baseline_capture_pending = False
                self.play.set_play_label("Refresh" if self.vision_ready else "Play")
            if self.play_active:
                self.stop_play(status)
        elif waiting and self._now() > self.capture_deadline:
            action = self.capture_action
            self.capture_action = None
            self.vision.set_status("Timed out waiting for a new frame")
            self.play.set_camera_status("Timed out waiting for a new frame; previous baseline preserved.")
            vision_log("Rejected: timed out waiting for a new frame")
            if action == "verify_stockfish":
                self._stockfish_check_ready("No frame arrived for Stockfish verification. Fix the camera connection, then press Check again.")
                return
            if action == "confirm_baseline":
                self._discard_pending_vision_baseline("Post-engine frame timed out; the previous baseline was preserved.")
            if action == "calibrate" and self.baseline_capture_pending:
                self.baseline_capture_pending = False
                self.play.set_play_label("Refresh" if self.vision_ready else "Play")
            if self.play_active:
                self.stop_play()
        elif self.camera_connected and frame is None:
            self.vision.set_status(status)
            self.play.set_camera_status(status)

    def close(self) -> None:
        self.save_vision_settings()
        self.engine_request_id += 1
        stop_camera_reader()
        try:
            self.arm_hardware.stop()
            self.arm_hardware.disconnect()
        except Exception:
            pass
        if self.engine is not None:
            try:
                self.engine.shutdown()
            except Exception:
                pass
        self.root.destroy()
