"""One-page, headless browser dashboard for the Raspberry Pi Chess Arm."""

from __future__ import annotations

import json
import mimetypes
import os
import queue
import signal
import sys
import threading
import time
import traceback
from collections import OrderedDict, deque
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import cv2
import numpy as np

from pi_terminal import PiChessArm
from vision.board_geometry import draw_board_overlay, orient_camera_frame
from vision.vision_camera import camera_snapshot, request_camera_frame, stop_camera_reader


HOST = os.getenv("CHESS_ARM_WEB_HOST", "0.0.0.0")
PORT = int(os.getenv("CHESS_ARM_WEB_PORT", "8765"))
ROOT = Path(__file__).resolve().parent
HTML = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
GEOMETRY_KEYS = {
    "board_origin_x_mm", "board_origin_y_mm", "square_mm", "board_surface_z_mm", "base_height_mm",
    "upper_arm_mm", "forearm_mm", "tool_length_mm", "board_yaw_deg", "approach_height_mm",
    "gripper_open_deg", "gripper_closed_deg", "move_ms",
}

class LogTee:
    def __init__(self, original, max_lines: int = 1500):
        self.original = original
        self.lines = deque(maxlen=max_lines)
        self.partial = ""
        self.next_id = 1
        self.lock = threading.Lock()

    def write(self, value: str) -> int:
        self.original.write(value)
        if value:
            with self.lock:
                self.partial += value
                while "\n" in self.partial:
                    line, self.partial = self.partial.split("\n", 1)
                    self.lines.append({"id": self.next_id, "text": line.rstrip("\r")})
                    self.next_id += 1
        return len(value)

    def flush(self) -> None:
        self.original.flush()

    def read_after(self, last_id: int) -> list[dict]:
        with self.lock:
            return [line for line in self.lines if line["id"] > last_id]


class PiWebController:
    def __init__(self, app: PiChessArm):
        self.app = app
        self.actions: queue.Queue[tuple[str, object]] = queue.Queue()
        self.stopping = threading.Event()
        self.action_thread = threading.Thread(target=self._action_loop, daemon=True, name="ChessArm web commands")
        self.action_thread.start()
        self.log = LogTee(sys.stdout)
        sys.stdout = self.log
        self.frame_lock = threading.Lock()
        self.frames: OrderedDict[int, object] = OrderedDict()
        self.pinned_frame_id: int | None = None
        self.pinned_since = 0.0
        self.edge_mode = False
        self.autoconnect_enabled = True
        from arm_control import serial_ports
        self.port_list = serial_ports()
        self.last_port_scan = 0.0
        self.last_ports = set(self.port_list)
        self.missing_port_scans = 0
        self.usb_connected = bool(self.port_list)

    def _action_loop(self) -> None:
        while not self.stopping.is_set():
            try:
                kind, value = self.actions.get(timeout=0.25)
            except queue.Empty:
                continue
            try:
                if kind == "command":
                    self._terminal_command(str(value))
                elif kind == "action":
                    name, payload = value
                    self.perform_action(str(name), payload if isinstance(payload, dict) else {})
            except Exception as exc:
                print(f"[ERROR] {type(exc).__name__}: {exc}", flush=True)
                traceback.print_exc()
            finally:
                self.actions.task_done()

    def queue_command(self, command: str) -> bool:
        if self.actions.qsize() >= 8:
            return False
        self.actions.put(("command", command))
        return True

    def queue_action(self, action: str, payload: dict) -> bool:
        if self.actions.qsize() >= 8:
            return False
        self.actions.put(("action", (action, payload)))
        return True

    def _terminal_command(self, raw: str) -> None:
        """Route browser terminal input exactly like the Windows unified terminal."""
        import re
        command = raw.strip()
        if not command:
            return
        self.app._print("Input", f"> {command}")
        lowered = command.lower()
        if lowered in ("help", "?"):
            self.app._print("System", "a1-->a3 = arm move · arm a1-->a3 = arm move · move e2e4 / Nf3 = game move")
            self.app._print("System", "Raw square-to-square commands use the arm. Use move before coordinates to update the chess game only.")
        elif lowered.startswith("arm "):
            self.app._submit_manual_arm(command[4:].strip())
        elif lowered.startswith(("move ", "game ")):
            self.app._manual_game_move(command.split(None, 1)[1] if len(command.split(None, 1)) > 1 else "")
        elif re.fullmatch(r"[a-h][1-8]\s*-->\s*[a-h][1-8]", lowered):
            self.app._submit_manual_arm(command)
        else:
            self.app._manual_game_move(command)

    def perform_action(self, action: str, data: dict) -> dict:
        import chess
        from arm_control import ArmPlanner, ArmPlanningError, save_arm_config
        from vision.board_geometry import detect_board, orientation_text, orient_camera_frame
        app = self.app
        if action == "play":
            if app.capture_busy:
                app.capture_cancel.set()
                from vision.vision_camera import cancel_camera_frame_requests
                cancel_camera_frame_requests()
                app._print("Vision", "Stopping the current camera capture…")
            elif app.pending_stockfish_move is not None and app.stockfish_stage == "check":
                app._verify_stockfish()
            elif app.pending_vision is not None:
                app._accept_vision()
            elif app.arm_busy or app.engine_thinking:
                app._print("System", "Wait for the arm or Stockfish to finish before starting Vision play.")
            elif app.vision_ready and app.detector.calibrated:
                app._refresh()
            else:
                app._play()
        elif action == "refresh": app._refresh()
        elif action == "accept": app._accept_vision()
        elif action == "reject":
            app.pending_vision = None
            app._print("Vision", "Candidate rejected. Baseline unchanged; correct the board and refresh again.")
        elif action in ("check", "verify"): app._verify_stockfish()
        elif action == "new": app._new_game()
        elif action == "undo": app._undo_turn()
        elif action == "flip": app.flipped = not app.flipped
        elif action == "board-move": app._manual_board_move(str(data.get("move", "")))
        elif action == "connect":
            self.autoconnect_enabled = True
            if not app.arm_connected and not app.arm_connecting:
                app.arm_retry_at = 0.0
                app._connect()
            else:
                print("[System] Game Control ESP32 is already connected or connecting.", flush=True)
        elif action == "disconnect":
            self.autoconnect_enabled = False
            stop_camera_reader()
            app.camera_started_port = ""
            app.hardware.stop()
            if app.arm_connected and app.arm_armed:
                app.hardware.disable()
            app.hardware.disconnect()
            app.arm_connected = app.arm_connecting = app.arm_armed = app.arm_enabling = False
            app._print("System", "Camera and arm disconnected.")
        elif action == "ports":
            from arm_control import serial_ports
            self.port_list = serial_ports()
            app._print("System", ", ".join(self.port_list) if self.port_list else "No USB serial devices detected.")
        elif action == "capture": self.request_snapshot()
        elif action == "manual-edges":
            if app.pending_stockfish_move is not None or app.arm_busy or app.engine_thinking:
                app._print("System", "Finish the Stockfish move check before changing board calibration.")
                return {"queued": True}
            frame_id = int(data.get("frame_id", -1))
            try:
                self.pin_frame(frame_id)
            except RuntimeError:
                _encoded, current_id = self.oriented_frame(None, overlay=False, crop=False)
                if current_id and current_id > 0:
                    try:
                        self.pin_frame(current_id)
                    except RuntimeError:
                        self.edge_mode = True
                        self.request_snapshot()
                else:
                    self.edge_mode = True
                    self.request_snapshot()
            self.edge_mode = True
            app._print("Vision", "Select the four board corners on the displayed frame.")
        elif action == "auto-edges":
            if app.pending_stockfish_move is not None or app.arm_busy or app.engine_thinking:
                app._print("System", "Finish the Stockfish move check before changing board calibration.")
                return {"queued": True}
            raw = app._await_camera_frame()
            oriented = orient_camera_frame(raw, mirror=bool(app.vision_settings.get("mirror", True)), flip=bool(app.vision_settings.get("flip", False)), rotate_ccw=int(app.vision_settings.get("rotate_ccw", 90)))
            corners = detect_board(oriented)
            if corners is None: raise RuntimeError("Automatic edge detection failed; select the four corners manually.")
            app.detector.set_manual_corners(oriented, corners)
            warped = app.detector.warp(oriented)
            if warped is None: raise RuntimeError("Automatic edges were found, but the board frame could not be processed.")
            app.detector._baseline = None
            app.detector.reset_tracking()
            app.latest_grid = app.detector.occupancy_grid(warped)
            app.vision_ready = False
            app._save_vision_settings()
            app._print("Vision", "Automatic board edges saved and the current frame reprocessed. Press Play for the baseline.")
        elif action == "settings":
            old_transform = tuple(app.vision_settings.get(key) for key in ("mirror", "flip", "rotate_ccw"))
            app.vision_settings.update({key:data[key] for key in ("a1_corner","files_axis","rotate_ccw","mirror","flip","show_grid","debug_occupancy") if key in data})
            app.vision_settings["show_grid"] = True
            app.vision_settings["verify_stockfish_moves"] = True
            if data.get("port"):
                app.vision_port = str(data["port"])
                app.arm_config["port"] = app.vision_port
            app.orientation = orientation_text(str(app.vision_settings.get("a1_corner", "أسفل يمين")), str(app.vision_settings.get("files_axis", "أفقي")))
            app.detector.update_settings({"orientation":app.orientation,"debug_occupancy":bool(app.vision_settings.get("debug_occupancy",False)),"average_frames":1,"calibration":app.detector.calibration})
            new_transform = tuple(app.vision_settings.get(key) for key in ("mirror", "flip", "rotate_ccw"))
            if new_transform != old_transform or data.get("port") is not None:
                with self.frame_lock:
                    self.frames.clear()
                    self.pinned_frame_id = None
                    self.pinned_since = 0.0
                self.edge_mode = False
            app._save_vision_settings()
        elif action == "engine-settings":
            app.skill = max(0, min(20, int(data.get("skill", app.skill))))
            app.think_ms = max(100, min(10000, int(data.get("think_ms", app.think_ms))))
            app._print("Engine", f"Skill {app.skill}; think time {app.think_ms} ms.")
        elif action == "calibration-confirmed":
            app.arm_config["calibration_confirmed"] = bool(data.get("value"))
            save_arm_config(app.arm_config)
        elif action == "motors":
            if app.arm_armed:
                app.hardware.disable()
                app.arm_armed = False
                app._print("Arm", "Motor release requested.")
            elif app.arm_connected: app._enable_motors()
            else:
                self.autoconnect_enabled = True
                app.arm_enable_retry_at = 0.0
                app._connect()
                app._print("Arm", "Connecting; motors will enable after the arm responds.")
        elif action == "stop": app.hardware.stop(); app._print("Arm", "STOP sent.")
        elif action == "home": self._set_pose([float(axis["home"]) for axis in app.arm_config["axes"]], "HOME")
        elif action == "assembly":
            angles=[]
            for i, axis in enumerate(app.arm_config["axes"]):
                if i == 3: value=float(app.arm_config.get("wrist_rotate_deg",90.0))
                elif i == 5: value=float(app.arm_config.get("gripper_open_deg",115.0))
                else:
                    direction=-1 if int(axis.get("direction",1))<0 else 1
                    base= (0.0,90.0,0.0,90.0,0.0,115.0)[i]
                    value=float(axis.get("zero",axis.get("home",90.0)))+direction*(base+float(axis.get("offset",0.0)))
                if not float(axis["lo"])<=value<=float(axis["hi"]): raise ValueError(f"تركيب CH{i}={value:.1f}° خارج حدود السيرفو.")
                angles.append(value)
            self._set_pose(angles,"تركيب الأذرع")
        elif action == "test-move": app._submit_manual_arm(f"{data.get('source','')}-->{data.get('destination','')}")
        elif action == "jog":
            channel=max(0,min(5,int(data.get("channel",0))))
            direction=-1 if int(data.get("direction",1))<0 else 1
            if app.arm_connected and app.arm_armed: app.arm_request_id+=1; app.hardware.jog_axis(channel,direction,app._arm_runtime_config(),app.arm_request_id,step=2.0)
            else: app._print("ERROR", "Connect the arm and enable the motors first.")
        elif action == "dry-run":
            config=app._arm_runtime_config();config["calibration_confirmed"]=True
            planner=ArmPlanner(config);board=chess.Board();board.push_uci("e2e4");quiet=[m for m in board.legal_moves if not board.is_capture(m)];passed=0
            for move in quiet:
                try: planner.plan_move(board,move,0);passed+=1
                except (ArmPlanningError,ValueError,TypeError) as exc: app._print("Dry run",f"{passed} quiet replies planned, then {board.san(move)}: {exc}. No command was sent.");break
            else: app._print("Dry run",f"All {passed} quiet replies planned. No command was sent.")
        elif action == "resync": app._resync()
        elif action == "save-geometry":
            for key,value in data.get("values",{}).items():
                if key in GEOMETRY_KEYS: app.arm_config[key]=float(str(value).replace(",","."))
            app.arm_config["calibration_confirmed"]=bool(data.get("calibration_confirmed"))
            save_arm_config(app.arm_config)
            app._print("Arm", "Board geometry saved.")
        elif action == "save-home":
            values=[float(str(value).replace(",",".")) for value in data.get("values",[])]
            if len(values)!=6: raise ValueError("Enter six HOME angles.")
            for i,(value,axis) in enumerate(zip(values,app.arm_config["axes"])):
                if not float(axis["lo"])<=value<=float(axis["hi"]): raise ValueError(f"CH{i} HOME is outside its servo limits.")
            for value,axis in zip(values,app.arm_config["axes"]): axis["home"]=value
            save_arm_config(app.arm_config)
            return {"saved":True,"message":"تم حفظ زوايا HOME في ملف المعايرة."}
        elif action == "save-servos":
            axes=data.get("axes",[])
            if len(axes)!=6: raise ValueError("Enter calibration values for all six channels.")
            for i,(values,axis) in enumerate(zip(axes,app.arm_config["axes"])):
                parsed={key:float(str(values[key]).replace(",",".")) for key in ("us0","us180","lo","hi","home","zero","direction","vmax","acc")}
                if not 0<=parsed["lo"]<parsed["hi"]<=180: raise ValueError(f"CH{i}: 0 ≤ min < max ≤ 180.")
                if not parsed["lo"]<=parsed["home"]<=parsed["hi"]: raise ValueError(f"CH{i} HOME is outside its limits.")
                if parsed["direction"] not in (-1,1): raise ValueError(f"CH{i} direction must be 1 or -1.")
                axis.update(parsed)
            app.arm_config["calibration_confirmed"]=bool(data.get("calibration_confirmed"));save_arm_config(app.arm_config)
            if app.arm_connected and not app.arm_armed: app.hardware.configure(app._arm_runtime_config())
            return {"saved":True,"message":"تم حفظ معايرة السيرفوهات."}
        else: raise ValueError(f"Unknown action: {action}")
        return {"queued":True}

    def _set_pose(self, angles: list[float], label: str) -> None:
        if not self.app.arm_connected or not self.app.arm_armed:
            self.app._print("ERROR", "Connect the arm and enable the motors before moving.")
            return
        if self.app.arm_busy:
            self.app._print("ERROR", "Arm is busy; wait for the current move to finish.")
            return
        self.app.arm_request_id += 1
        self.app.active_arm_request = self.app.arm_request_id
        self.app.arm_move_kind = "manual"
        self.app.arm_busy = True
        self.app.hardware.set_pose(angles,self.app._arm_runtime_config(),self.app.arm_request_id,label)
        self.app._print("Arm",f"Moving to {label}…")

    def request_snapshot(self) -> None:
        request_camera_frame(replace_pending=True)

    def state(self) -> dict:
        import chess
        from arm_control import compute_workspace_coverage
        _frame, camera_status, frame_id = camera_snapshot()
        candidate = self.app.pending_vision
        pending = None
        if candidate is not None:
            move = candidate[0]
            pending = f"{chess.square_name(move.from_square)}-->{chess.square_name(move.to_square)}"
        elif self.app.pending_stockfish_move is not None:
            move = self.app.pending_stockfish_move
            pending = f"Stockfish {chess.square_name(move.from_square)}-->{chess.square_name(move.to_square)}"
        arm_status = "moving" if self.app.arm_busy else "connected" if self.app.arm_connected else "connecting" if self.app.arm_connecting else "offline"
        pieces = {
            chess.square_name(square): ("w" if piece.color else "b") + piece.symbol().lower()
            for square, piece in self.app.board.piece_map().items()
        }
        try:
            expected = self.app._expected_grid().tolist()
        except Exception:
            expected = None
        observed = self.app.latest_grid.tolist() if self.app.latest_grid is not None else None
        if observed is None:
            occupancy_status = "Game position shown; capture a frame to compare" if expected else "Waiting for a camera frame"
        elif expected is None:
            occupancy_status = "Camera occupancy; no game position to compare"
        else:
            import numpy as np
            grid = np.asarray(observed)
            target = np.asarray(expected)
            known = grid <= 2
            uncertain = int((~known).sum())
            matches = int(((grid == target) & known).sum())
            mismatches = int((known & (grid != target)).sum())
            occupancy_status = f"Camera vs game: {matches}/64 match · {mismatches} differ · {uncertain} uncertain"
        pending_action = self.app.pending_vision is not None
        play_label = "Stop" if self.app.capture_busy else "Check…" if self.app.pending_stockfish_move is not None and self.app.stockfish_stage == "arm_moving" else "Check again" if self.app.pending_stockfish_move is not None and self.app.stockfish_stage == "check" else "Play" if pending_action else "Refresh" if self.app.vision_ready else "Play"
        try:
            workspace = compute_workspace_coverage(self.app.arm_config)
        except Exception:
            workspace = {}
        config = json.loads(json.dumps(self.app.arm_config))
        vision = dict(self.app.vision_settings)
        vision.update({"port": self.app.vision_port, "baud": str(self.app.vision_baud)})
        last_move = self.app.board.peek().uci() if self.app.board.move_stack else None
        san_moves = self.app._san_moves()
        formatted_moves = [f"{i // 2 + 1}. {san}" if i % 2 == 0 else san for i, san in enumerate(san_moves)]
        game_message = (f"A Vision move is waiting: {pending}. Press Play to accept it." if pending_action else f"Stockfish move: {pending}." if self.app.pending_stockfish_move is not None else "Capturing camera frame…" if self.app.capture_busy else "Click Play to start. The camera will capture the baseline." if not self.app.vision_ready and not self.app.board.move_stack else "You play White. Click a piece, or type a move." if self.app.board.turn == chess.WHITE else "Stockfish is playing Black.")
        arm_label = "moving" if self.app.arm_busy else "auto on" if self.app.arm_connected and self.app.arm_armed else "connected" if self.app.arm_connected else "connecting" if self.app.arm_connecting else "off"
        return {
            "connected": self.app.arm_connected,
            "arm_status": arm_status,
            "arm_status_text": arm_status,
            "arm_label": arm_label,
            "motors": self.app.arm_armed,
            "port": self.app.arm_port,
            "camera_connected": bool(self.app.camera_started_port),
            "usb_connected": self.usb_connected,
            "camera_status": camera_status,
            "panel_status": "Bridge connected over the camera USB port" if self.app.camera_started_port else "Shares the camera bridge USB connection",
            "camera_ready": camera_status.startswith(("وصل فريم", "ESP32 متصل")) or "frame" in camera_status.lower() or "جاهزة" in camera_status,
            "engine": self.app.engine.name if self.app.engine else "missing",
            "engine_status": f"Ready: {self.app.engine.name}" if self.app.engine else "Stockfish was not found in engines/.",
            "evaluation": self.app.evaluation,
            "skill": self.app.skill,
            "think_ms": self.app.think_ms,
            "turn": "white" if self.app.board.turn else "black",
            "baseline": self.app.detector.calibrated,
            "pending_move": pending,
            "frame_id": frame_id,
            "fen": self.app.board.fen(),
            "pieces": pieces,
            "legal_moves": [move.uci() for move in self.app.board.legal_moves],
            "last_move": last_move,
            "moves": formatted_moves,
            "game_message": game_message,
            "play_label": play_label,
            "vision_settings": vision,
            "arm_config": config,
            "current_angles": list(self.app.hardware.current_angles),
            "workspace": workspace,
            "observed_grid": observed,
            "expected_grid": expected,
            "occupancy_status": occupancy_status,
            "ports": list(self.port_list),
            "edge_mode": self.edge_mode,
            "flipped": self.app.flipped,
        }

    def oriented_frame(self, frame_id: int | None = None, *, overlay: bool = False, crop: bool = False):
        raw, _status, current_id = camera_snapshot()
        cache_id = current_id
        if frame_id is not None:
            with self.frame_lock:
                oriented = self.frames.get(frame_id)
            if oriented is not None:
                cache_id = frame_id
            if oriented is None and frame_id != current_id:
                return None, current_id
        else:
            oriented = None
        if oriented is None:
            if raw is None:
                return None, current_id
            oriented = orient_camera_frame(
                raw,
                mirror=bool(self.app.vision_settings.get("mirror", True)),
                flip=bool(self.app.vision_settings.get("flip", False)),
                rotate_ccw=int(self.app.vision_settings.get("rotate_ccw", 90)),
            )
        raw_oriented = oriented
        has_outline = self.app.detector.lock_outline(oriented)
        if crop and has_outline:
            # Show only the board, with a small margin so pieces at the outer
            # squares remain visible. This is display-only; analysis still
            # uses the un-cropped frame and the detector's saved corners.
            corners = np.asarray(self.app.detector.corners, dtype=np.float32).reshape(4, 2)
            center = corners.mean(axis=0)
            expanded = center + (corners - center) * 1.025
            height, width = oriented.shape[:2]
            expanded[:, 0] = np.clip(expanded[:, 0], 0, width - 1)
            expanded[:, 1] = np.clip(expanded[:, 1], 0, height - 1)
            size = 512
            target = np.asarray([[0, 0], [size - 1, 0], [size - 1, size - 1], [0, size - 1]], dtype=np.float32)
            transform = cv2.getPerspectiveTransform(expanded, target)
            oriented = cv2.warpPerspective(oriented, transform, (size, size), flags=cv2.INTER_LINEAR)
            if overlay:
                square = np.asarray([[0, 0], [size - 1, 0], [size - 1, size - 1], [0, size - 1]], dtype=np.float32)
                oriented = draw_board_overlay(oriented, square, show_grid=True)
        elif overlay:
            oriented = draw_board_overlay(oriented, self.app.detector.corners, show_grid=True)
        ok, encoded = cv2.imencode(".jpg", oriented, [cv2.IMWRITE_JPEG_QUALITY, 84])
        if not ok:
            return None, current_id
        with self.frame_lock:
            self.frames[cache_id] = raw_oriented.copy()
            self.frames.move_to_end(cache_id)
            while len(self.frames) > 16:
                removable = next((key for key in self.frames if key != self.pinned_frame_id), None)
                if removable is None:
                    break
                del self.frames[removable]
            if self.edge_mode and self.pinned_frame_id is None:
                self.pinned_frame_id = cache_id
                self.pinned_since = time.monotonic()
        return encoded.tobytes(), frame_id if frame_id is not None else current_id

    def pin_frame(self, frame_id: int) -> None:
        with self.frame_lock:
            if frame_id not in self.frames:
                raise RuntimeError("Refresh the camera frame, then start edge selection again.")
            self.pinned_frame_id = frame_id
            self.pinned_since = time.monotonic()

    def release_frame(self) -> None:
        with self.frame_lock:
            self.pinned_frame_id = None
            self.pinned_since = 0.0

    def save_corners(self, frame_id: int, corners: list) -> None:
        if self.app.capture_busy:
            raise RuntimeError("Wait for the current camera operation to finish before changing board edges.")
        with self.frame_lock:
            frame = self.frames.get(int(frame_id))
            if frame is None:
                raise RuntimeError("That camera frame expired. Refresh the frame and select the corners again.")
            self.app.detector.set_manual_corners(frame, corners)
            warped = self.app.detector.warp(frame)
            if warped is None:
                raise RuntimeError("The selected corners could not be processed.")
            # New corners change the perspective transform, so an old warped
            # baseline must be captured again from Play.
            self.app.detector._baseline = None
            self.app.detector.reset_tracking()
            self.app.latest_grid = self.app.detector.occupancy_grid(warped)
            self.app.vision_ready = False
            self.app._save_vision_settings()
            self.pinned_frame_id = None
            self.pinned_since = 0.0
            self.edge_mode = False
        print("[Vision] Four board corners saved and the current frame was reprocessed. Press Play to capture the baseline.", flush=True)

    def _scan_usb(self, now: float) -> None:
        if now - self.last_port_scan < 0.75:
            return
        self.last_port_scan = now
        from arm_control import serial_ports
        ports = serial_ports()
        current = set(ports)
        added = current - self.last_ports
        self.port_list = ports
        active_port = self.app.arm_port or self.app.camera_started_port
        bridge_expected = bool(self.app.arm_connected or self.app.arm_connecting or self.app.camera_started_port)
        device_path_present = bool(active_port and Path(active_port).exists())
        self.usb_connected = bool(current) or device_path_present
        if active_port and bridge_expected and active_port not in current and not device_path_present:
            self.missing_port_scans += 1
            # A serial port can disappear briefly while the ESP32 reboots
            # during its camera-ready handshake. Require several consecutive
            # missing scans before treating that as a physical USB removal.
            if self.missing_port_scans >= 6:
                self.autoconnect_enabled = True
                self.release_frame()
                self.edge_mode = False
                self.app.reset_after_usb_removal()
                self.missing_port_scans = 0
        else:
            self.missing_port_scans = 0
        if added and self.autoconnect_enabled and not self.app.arm_connected and not self.app.arm_connecting:
            self.app.arm_retry_at = 0.0
        self.last_ports = current

    def tick(self) -> None:
        now = time.monotonic()
        self._scan_usb(now)
        if self.pinned_frame_id is not None and now - self.pinned_since > 90.0:
            self.release_frame()
            print("[Vision] Expired edge selection released; start selecting the corners again.", flush=True)
        if self.autoconnect_enabled and not self.app.arm_connected and not self.app.arm_connecting and now >= self.app.arm_retry_at:
            self.app._connect()
        if self.app.arm_connected and not self.app.arm_armed and not self.app.arm_enabling and now >= self.app.arm_enable_retry_at:
            self.app._enable_motors()
        self.app._pump()
        if self.app.pending_action is not None:
            action = self.app.pending_action
            self.app.pending_action = None
            if self.actions.qsize() < 8:
                self.actions.put(("action", (action, {})))

    def shutdown(self) -> None:
        self.stopping.set()
        sys.stdout = self.log.original
        self.app.shutdown()


class Handler(BaseHTTPRequestHandler):
    controller: PiWebController

    def log_message(self, fmt, *args):
        message = fmt % args
        if ' 4' in message or ' 5' in message:
            print("[HTTP] " + message, flush=True)

    def _send(self, status: int, body: bytes, content_type: str, headers: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, str(value))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: dict):
        self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _body(self):
        size = int(self.headers.get("Content-Length", "0"))
        if size < 0 or size > 65536:
            raise ValueError("Request body is too large.")
        return json.loads(self.rfile.read(size).decode("utf-8"))

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/":
            return self._send(200, HTML.encode("utf-8"), "text/html; charset=utf-8")
        if parsed.path.startswith("/web/"):
            relative = unquote(parsed.path.removeprefix("/web/"))
            if relative not in {"style.css", "app.js"}:
                return self._json(404, {"error": "Not found"})
            path = ROOT / "web" / relative
            content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            return self._send(200, path.read_bytes(), content_type + ("; charset=utf-8" if content_type.startswith("text/") or "javascript" in content_type else ""))
        if parsed.path.startswith("/models/chess2d/"):
            name = Path(unquote(parsed.path.rsplit("/",1)[-1])).name
            if name not in {f"{color}_{piece}.png" for color in ("white","black") for piece in ("pawn","knight","bishop","rook","queen","king")}:
                return self._json(404, {"error":"Not found"})
            path = ROOT / "models" / "chess2d" / name
            return self._send(200,path.read_bytes(),"image/png")
        if parsed.path == "/api/state":
            return self._json(200, self.controller.state())
        if parsed.path == "/api/logs":
            try:
                after = int(parse_qs(parsed.query).get("after", ["0"])[0])
            except ValueError:
                after = 0
            return self._json(200, {"items": self.controller.log.read_after(after)})
        if parsed.path == "/frame.jpg":
            try:
                frame_id = int(parse_qs(parsed.query).get("id", ["0"])[0]) or None
            except ValueError:
                frame_id = None
            overlay = parse_qs(parsed.query).get("overlay", ["0"])[0] == "1"
            crop = parse_qs(parsed.query).get("crop", ["0"])[0] == "1"
            encoded, current_id = self.controller.oriented_frame(frame_id, overlay=overlay, crop=crop)
            if encoded is None:
                return self._send(503, b"Waiting for camera frame", "text/plain; charset=utf-8")
            return self._send(200, encoded, "image/jpeg", {"X-Frame-Id": current_id})
        return self._json(404, {"error": "Not found"})

    def do_POST(self):
        try:
            payload = self._body()
            if not isinstance(payload, dict):
                raise ValueError("Expected a JSON object.")
            parsed = urlparse(self.path)
            if parsed.path == "/api/command":
                command = str(payload.get("command", "")).strip()
                if not command or len(command) > 120:
                    raise ValueError("Enter a command up to 120 characters.")
                if not self.controller.queue_command(command):
                    return self._json(429, {"error": "Command queue is busy; wait for it to finish."})
                return self._json(202, {"queued": True})
            if parsed.path == "/api/snapshot":
                self.controller.request_snapshot()
                return self._json(202, {"queued": True})
            if parsed.path == "/api/action":
                action = str(payload.get("action", "")).strip()
                if not action or len(action) > 40:
                    raise ValueError("Choose a valid action.")
                if action == "play" and self.controller.app.capture_busy:
                    self.controller.app.capture_cancel.set()
                    from vision.vision_camera import cancel_camera_frame_requests
                    cancel_camera_frame_requests()
                    self.controller.app._print("Vision", "Stopping the current camera capture…")
                    return self._json(202, {"queued": True, "stopping": True})
                if action in {"save-home", "save-servos"}:
                    return self._json(200, self.controller.perform_action(action, payload))
                if not self.controller.queue_action(action, payload):
                    return self._json(429, {"error": "Command queue is busy; wait for it to finish."})
                return self._json(202, {"queued": True})
            if parsed.path == "/api/settings":
                if not self.controller.queue_action("settings", payload):
                    return self._json(429, {"error": "Command queue is busy; wait for it to finish."})
                return self._json(202, {"queued": True})
            if parsed.path == "/api/edge-lock":
                if payload.get("release"):
                    self.controller.release_frame()
                    self.controller.edge_mode = False
                    return self._json(200, {"released": True})
                self.controller.pin_frame(int(payload.get("frame_id", -1)))
                return self._json(200, {"locked": True})
            if parsed.path == "/api/corners":
                corners = payload.get("corners")
                if not isinstance(corners, list) or len(corners) != 4:
                    raise ValueError("Select exactly four board corners.")
                self.controller.save_corners(int(payload.get("frame_id", -1)), corners)
                return self._json(200, {"saved": True, "message": "Edges saved and current frame reprocessed. Press Play to capture the baseline."})
            return self._json(404, {"error": "Not found"})
        except (ValueError, TypeError, RuntimeError, json.JSONDecodeError) as exc:
            return self._json(400, {"error": str(exc)})


def main() -> None:
    app = PiChessArm()
    controller = PiWebController(app)
    Handler.controller = controller
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    stopped = threading.Event()

    def stop(_signum, _frame):
        stopped.set()

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    server_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
    server_thread.start()
    print(f"Chess Arm Pi dashboard listening at http://0.0.0.0:{PORT}/", flush=True)
    print("USB auto-connect and motor startup are active. Open this address from the laptop on the same network.", flush=True)
    if app.engine is None:
        print("[ERROR] Stockfish was not found; check the bundled ARM64 engine.", flush=True)
    try:
        while not stopped.wait(0.1):
            controller.tick()
    finally:
        server.shutdown()
        server.server_close()
        controller.shutdown()
        server_thread.join(timeout=2.0)


if __name__ == "__main__":
    main()
