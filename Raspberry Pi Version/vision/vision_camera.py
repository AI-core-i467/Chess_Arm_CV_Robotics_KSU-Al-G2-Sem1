"""ESP32 bridge camera reader and a small standalone preview window.

Move detection lives in ``vision.detector``. This module keeps the serial
protocol and the public helpers the rest of the app imports.
"""

from __future__ import annotations

import argparse
import queue
import struct
import threading
import time
import tkinter as tk
import zlib
from tkinter import ttk

import cv2
import numpy as np
import serial
from PIL import Image, ImageTk
from serial.tools import list_ports
from game_panel_link import GamePanelCamera

from vision.board_geometry import (
    BOARD_CORNER_OPTIONS,
    DEFAULT_BOARD_ORIENTATION,
    FILES_AXIS_OPTIONS,
    detect_board,
    draw_board_overlay,
    order_corners,
    orient_camera_frame,
    orientation_text,
    square_name_from_image_cell,
)
from vision.detector import OccupancyDetector, vision_log

MAGIC = b"ECAM"
READY_LINE = b"EACK,CAM,1"
PING_COMMAND = b"PING\n"
CAMERA_PROBE_COMMAND = b"CAMERA?\n"
CAPTURE_COMMAND = b"CAPTURE\n"
MAX_JPEG_SIZE = 1_200_000
READY_TIMEOUT_S = 15.0
BRIDGE_READY_TIMEOUT_S = 6.0
CAMERA_PROBE_TIMEOUT_S = 7.0
CAMERA_READY_ATTEMPTS = 3
FRAME_TIMEOUT_S = 30.0
DISPLAY_INTERVAL_MS = 100
LCD_COLUMNS = 16

state_lock = threading.Lock()
latest_frame: np.ndarray | None = None
latest_frame_id = 0
serial_status = "بانتظار الاتصال بالكاميرا"
capture_requests: queue.Queue[None] = queue.Queue()
reader_stop = threading.Event()
reader_thread: threading.Thread | None = None
reader_generation = 0
panel_button_events: queue.SimpleQueue[str] = queue.SimpleQueue()
panel_debug_events: queue.SimpleQueue[str] = queue.SimpleQueue()
panel_display_lock = threading.Lock()
panel_display = ("CHESS ARM", "PRESS PLAY")


def set_panel_display(line1: str, line2: str) -> None:
    """Queue two ASCII LCD rows for the ESP32 bridge to display."""
    def row(value: str) -> str:
        printable = "".join(char if 32 <= ord(char) <= 126 else " " for char in str(value))
        return printable[:LCD_COLUMNS].ljust(LCD_COLUMNS)

    global panel_display
    with panel_display_lock:
        panel_display = (row(line1), row(line2))


def _send_panel_display(connection: serial.Serial, last_display: tuple[str, str] | None) -> tuple[str, str]:
    with panel_display_lock:
        display = panel_display
    if display != last_display:
        connection.write(f"D|{display[0]}|{display[1]}\n".encode("ascii"))
        connection.flush()
    return display


def _route_bridge_line(message: bytes) -> None:
    text = message.decode("ascii", errors="replace").strip()
    if text.startswith("BUTTON|"):
        button = text.partition("|")[2]
        aliases = {
            "REFRESH_CHECK": "REFRESH_CHECK",
            "PLAY_STOP": "PLAY_STOP",
            # Compatibility with the previous bridge firmware. Its GPIO32
            # event was PLAY and GPIO33 was CHECK.
            "PLAY": "REFRESH_CHECK",
            "CHECK": "PLAY_STOP",
        }
        action = aliases.get(button)
        if action is not None:
            panel_button_events.put(action)
        else:
            panel_debug_events.put(f"UNKNOWN_BUTTON|{button}")
    elif text.startswith("DBG|"):
        panel_debug_events.put(text[4:])


def _read_packet_prefix(connection: serial.Serial, deadline: float, generation: int) -> tuple[bytes | None, str | None]:
    """Skip bridge button lines until the camera packet header or error arrives."""
    candidate = bytearray()
    line = bytearray()
    while _reader_active(generation) and time.monotonic() < deadline:
        value = connection.read(1)
        if not value:
            continue
        candidate.extend(value)
        if len(candidate) <= len(MAGIC) and MAGIC.startswith(candidate):
            if len(candidate) == len(MAGIC):
                return bytes(candidate), None
            continue
        line.extend(candidate)
        candidate.clear()
        if value == b"\n":
            message = bytes(line).strip().removesuffix(b"\r")
            line.clear()
            if message.startswith(b"EERR,"):
                return None, message.decode("ascii", errors="replace")
            _route_bridge_line(message)
    if line:
        return None, bytes(line).decode("ascii", errors="replace").strip()
    return None, "timed out waiting for image header"


def _reader_active(generation: int) -> bool:
    return generation == reader_generation and not reader_stop.is_set()


def _read_exact(connection: serial.Serial, size: int, deadline: float, generation: int) -> bytes:
    data = bytearray()
    while len(data) < size and _reader_active(generation) and time.monotonic() < deadline:
        chunk = connection.read(size - len(data))
        if chunk:
            data.extend(chunk)
    return bytes(data)


def _wait_for_ready(connection: serial.Serial, generation: int, *, force_probe: bool = False) -> str | None:
    """Check the USB bridge, then issue one bounded camera readiness probe."""
    global serial_status
    started = time.monotonic()
    deadline = started + READY_TIMEOUT_S
    bridge_deadline = started + BRIDGE_READY_TIMEOUT_S
    line = bytearray()
    bridge_ready = False
    camera_attempt = 0
    camera_deadline = 0.0
    next_bridge_ping = 0.0

    def start_camera_probe(attempt: int, force: bool = False) -> None:
        nonlocal camera_attempt, camera_deadline, line
        camera_attempt = attempt
        camera_deadline = min(deadline, time.monotonic() + CAMERA_PROBE_TIMEOUT_S)
        line.clear()
        with state_lock:
            serial_status = f"فحص جاهزية الكاميرا {attempt}/{CAMERA_READY_ATTEMPTS}..."
        panel_debug_events.put(f"CAMERA_PROBE_ATTEMPT|{attempt}/{CAMERA_READY_ATTEMPTS}")
        connection.write(b"CAMERA!\n" if (force_probe or force) else CAMERA_PROBE_COMMAND)
        connection.flush()

    while _reader_active(generation) and time.monotonic() < deadline:
        now = time.monotonic()
        if not bridge_ready and now >= next_bridge_ping:
            # Opening a COM port may reset the ESP32; retry PING while it boots.
            with state_lock:
                serial_status = "بفحص اتصال USB مع ESP32..."
            connection.write(PING_COMMAND)
            connection.flush()
            next_bridge_ping = now + 0.5
        if not bridge_ready and now >= bridge_deadline:
            break
        if bridge_ready and camera_attempt == 0:
            start_camera_probe(1)
        value = connection.read(1)
        if not value:
            if bridge_ready and time.monotonic() >= camera_deadline:
                if camera_attempt == 1:
                    # One silent probe gets a single forced re-init retry; a
                    # longer burst of back-to-back CAMERA! resets keeps the
                    # ESP32-CAM perpetually rebooting and it never answers.
                    start_camera_probe(camera_attempt + 1, force=True)
                    continue
                panel_debug_events.put(f"CAMERA_PROBE_TIMEOUT|{camera_attempt}/{CAMERA_READY_ATTEMPTS}")
                return "camera did not acknowledge CAMERA? after retries"
            continue
        if value == b"\n":
            message = bytes(line).strip().removesuffix(b"\r")
            line.clear()
            if message.startswith(b"EERR,") and not (
                bridge_ready and message.startswith(b"EERR,CAMERA_NOT_READY")
            ):
                return message.decode("ascii", errors="replace")
            if not bridge_ready and message == b"EACK,1":
                bridge_ready = True
                panel_debug_events.put("USB_BRIDGE_READY")
                with state_lock:
                    serial_status = "ESP32 متصل عبر USB؛ بفحص الكاميرا الآن..."
                start_camera_probe(1)
                continue
            if bridge_ready and message == READY_LINE:
                panel_debug_events.put("CAMERA_READY_ACK")
                return None
            if bridge_ready and message.startswith(b"EERR,CAMERA_NOT_READY"):
                panel_debug_events.put(f"CAMERA_PROBE_REJECTED|{camera_attempt}/{CAMERA_READY_ATTEMPTS}")
                if camera_attempt == 1:
                    # Retry once with the forced camera re-init command; a
                    # longer burst of CAMERA! resets wedges the camera instead
                    # of recovering it.
                    start_camera_probe(camera_attempt + 1, force=True)
                    continue
                return message.decode("ascii", errors="replace")
            _route_bridge_line(message)
        elif len(line) < 160:
            line.extend(value)
        else:
            line.clear()
    if not _reader_active(generation):
        return "camera reader stopped"
    if not bridge_ready:
        return "bridge no response to PING; check the USB port, baud rate, and bridge firmware"
    return "camera no response to CAMERA?; check ESP32-CAM power, UART wiring, and firmware"


def _read_jpeg_frame(connection: serial.Serial, generation: int, timeout_s: float) -> tuple[np.ndarray | None, str | None]:
    """Read one length- and CRC-checked ECAM packet after CAPTURE."""
    deadline = time.monotonic() + timeout_s
    prefix, prefix_error = _read_packet_prefix(connection, deadline, generation)
    if prefix_error:
        return None, prefix_error
    if prefix != MAGIC:
        return None, "timed out waiting for image header"

    metadata = _read_exact(connection, 8, deadline, generation)
    if len(metadata) != 8:
        return None, f"incomplete ECAM packet header ({len(metadata)}/8 bytes received)"
    length, expected_crc = struct.unpack(">II", metadata)
    if length == 0 or length > MAX_JPEG_SIZE:
        return None, f"invalid JPEG length {length}"
    # Scale the deadline to the selected baud rate and payload size. This also
    # leaves room for USB-UART buffering pauses on slower adapters.
    transfer_timeout = max(timeout_s, 5.0 + (length * 10.0 / max(connection.baudrate, 1)) * 2.5)
    deadline = time.monotonic() + transfer_timeout
    jpeg = _read_exact(connection, length, deadline, generation)
    if len(jpeg) != length:
        return None, f"incomplete JPEG payload ({len(jpeg)}/{length} bytes received at {connection.baudrate} baud)"
    actual_crc = zlib.crc32(jpeg) & 0xFFFFFFFF
    if actual_crc != expected_crc:
        return None, f"JPEG checksum mismatch (received {actual_crc:08X}, expected {expected_crc:08X})"
    frame = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        return None, "JPEG checksum passed but the image could not be decoded"
    return frame, None


def serial_reader(port: str, baud: int, generation: int = 0) -> None:
    """Read one fresh ECAM JPEG for each capture request."""
    global latest_frame, latest_frame_id, serial_status
    while _reader_active(generation):
        try:
            with GamePanelCamera(port, int(baud)) as connection:
                connection.reset_input_buffer()
                if reader_stop.wait(0.4) or not _reader_active(generation):
                    return
                with state_lock:
                    serial_status = f"جاهز على {port} — اضغط «التقاط فريم»"
                last_display: tuple[str, str] | None = None
                bridge_receive = bytearray()
                consecutive_frame_failures = 0
                # Verify the bridge and camera as soon as the port opens, even
                # when the user has not requested a frame yet.
                with connection.camera_transaction():
                    ready_error = _wait_for_ready(connection, generation)
                camera_ready = ready_error is None
                force_camera_probe = False
                if ready_error is None:
                    with state_lock:
                        serial_status = f"ESP32 متصل؛ الكاميرا جاهزة على {port}"
                elif ready_error.startswith("bridge no response"):
                    with state_lock:
                        serial_status = f"الـESP32 لم يرد على PING: {ready_error}"
                else:
                    with state_lock:
                        serial_status = f"الكاميرا لم تؤكد جاهزيتها عبر الـESP32: {ready_error}"
                while _reader_active(generation):
                    try:
                        capture_requests.get_nowait()
                    except queue.Empty:
                        # The bridge shares this USB link with LCD updates and buttons.
                        last_display = _send_panel_display(connection, last_display)
                        inbound = connection.read(128)
                        if inbound:
                            bridge_receive.extend(inbound)
                        while b"\n" in bridge_receive:
                            raw, _, remainder = bridge_receive.partition(b"\n")
                            bridge_receive = bytearray(remainder)
                            if raw:
                                _route_bridge_line(raw)
                        continue
                    if not _reader_active(generation):
                        return
                    # Discard any late tail from a timed-out transfer before the handshake.
                    try:
                        stale = connection.in_waiting
                        if stale:
                            connection.read(stale)
                    except (serial.SerialException, OSError):
                        raise
                    with connection.camera_transaction():
                        # Keep the acknowledged camera-ready state. Re-probe with
                        # a forced camera re-init when readiness was lost; if it
                        # still fails, drop the port so the outer loop reopens
                        # it and hardware-resets the bridge and the camera.
                        if not camera_ready:
                            ready_error = _wait_for_ready(
                                connection, generation, force_probe=force_camera_probe,
                            )
                            if ready_error is None:
                                force_camera_probe = False
                        else:
                            ready_error = None
                        if ready_error is not None:
                            frame, frame_error = None, ready_error
                        else:
                            last_display = _send_panel_display(connection, last_display)
                            connection.write(CAPTURE_COMMAND)
                            connection.flush()
                            with state_lock:
                                serial_status = "جارٍ التقاط فريم جديد..."
                            frame, frame_error = _read_jpeg_frame(connection, generation, FRAME_TIMEOUT_S)
                    if frame is None:
                        camera_ready = False
                        force_camera_probe = True
                        consecutive_frame_failures += 1
                        with state_lock:
                            serial_status = f"تعذر استلام الفريم من {port}: {frame_error}"
                        if consecutive_frame_failures >= CAMERA_READY_ATTEMPTS:
                            # Soft retries are exhausted; the camera is wedged
                            # (typical after arm motion). Break so the outer
                            # loop reopens the port and resets the hardware.
                            vision_log(f"Camera wedged after {consecutive_frame_failures} failed frames; resetting the USB bridge.")
                            with state_lock:
                                serial_status = "إعادة تهيئة الكاميرا والـESP32 بعد تكرار الفشل..."
                            reader_stop.wait(2.0)
                            break
                        continue
                    consecutive_frame_failures = 0
                    camera_ready = True
                    with state_lock:
                        latest_frame = frame
                        latest_frame_id += 1
                        serial_status = f"وصل فريم جديد من {port}"
        except (serial.SerialException, OSError) as exc:
            with state_lock:
                serial_status = f"تعذّر فتح {port}: {exc}"
            reader_stop.wait(2)
        except Exception as exc:
            with state_lock:
                serial_status = f"خطأ قراءة مؤقت من {port}: {exc}"
            reader_stop.wait(1)


def start_camera_reader(port: str, baud: int = 460800) -> None:
    """Start or replace the background camera thread."""
    global reader_thread, latest_frame, latest_frame_id, serial_status
    stop_camera_reader()
    while True:
        try:
            capture_requests.get_nowait()
        except queue.Empty:
            break
    with state_lock:
        latest_frame = None
        latest_frame_id = 0
        serial_status = f"جارٍ الاتصال بالكاميرا على {port}..."
    reader_stop.clear()
    reader_thread = threading.Thread(
        target=serial_reader,
        args=(port, int(baud), reader_generation),
        daemon=True,
        name="ChessArm vision camera",
    )
    reader_thread.start()


def stop_camera_reader() -> None:
    """Stop the camera thread if it is running."""
    global serial_status, reader_generation
    reader_generation += 1
    reader_stop.set()
    if reader_thread is not None and reader_thread.is_alive():
        reader_thread.join(timeout=0.75)
    with state_lock:
        serial_status = "الكاميرا غير متصلة"


def request_camera_frame(*, replace_pending: bool = False) -> None:
    """Queue one frame request; the reader checks the bridge before CAPTURE."""
    global serial_status
    if replace_pending:
        cancel_camera_frame_requests()
    capture_requests.put_nowait(None)
    with state_lock:
        serial_status = "طلب التقاط في قائمة الانتظار؛ بانتظار تأكيد الكاميرا"


def cancel_camera_frame_requests() -> None:
    """Discard capture commands that have not yet been sent to the camera."""
    while True:
        try:
            capture_requests.get_nowait()
        except queue.Empty:
            return


def camera_snapshot() -> tuple[np.ndarray | None, str, int]:
    """Copy the latest frame, status text, and monotonically increasing frame id."""
    with state_lock:
        frame = None if latest_frame is None else latest_frame.copy()
        return frame, serial_status, latest_frame_id


def publish_preview_frame(frame: np.ndarray, label: str = "معاينة صورة محلية") -> None:
    """Publish a local image through the same preview path used by the camera."""
    global latest_frame, latest_frame_id, serial_status
    with state_lock:
        latest_frame = frame.copy()
        latest_frame_id += 1
        serial_status = label


def rgb_hex(frame: np.ndarray, point: tuple[int, int]) -> tuple[tuple[int, int, int], str]:
    x, y = point
    b, g, r = (int(value) for value in frame[y, x])
    rgb = (r, g, b)
    return rgb, f"#{r:02X}{g:02X}{b:02X}"


class FrameDifferenceAnalyzer:
    """Backward-compatible wrapper around :class:`OccupancyDetector`.

    It returns coordinate proposals only; the game/controller decides whether
    a proposal is legal and whether it should be applied.
    """

    def __init__(self, orientation: str = DEFAULT_BOARD_ORIENTATION) -> None:
        self.orientation = orientation
        self.board_corners: np.ndarray | None = None
        self.detector = OccupancyDetector({"orientation": orientation, "debug_occupancy": False})
        self._ready = False

    def detect_board(self, frame: np.ndarray) -> bool:
        if self.detector.corners is None:
            self.detector.corners = detect_board(frame)
        self.board_corners = self.detector.corners
        return self.board_corners is not None

    def square_name(self, row: int, col: int) -> str:
        return square_name_from_image_cell(row, col, self.orientation)

    def reset_baseline(self) -> None:
        self._ready = False
        self.detector.clear_frames()

    def reset_board(self) -> None:
        self.detector.reset_outline()
        self.board_corners = None
        self.reset_baseline()

    def capture(self, frame: np.ndarray, *, save_baseline: bool = False, inspection: dict | None = None) -> dict:
        del inspection
        warped = self.detector.warp(orient_camera_frame(frame) if frame.ndim == 3 else frame)
        # ``frame`` is already oriented by the desktop app. Try the raw frame when
        # the oriented warp fails so either calling convention still finds a board.
        if warped is None:
            self.detector.corners = None
            warped = self.detector.warp(frame)
        self.board_corners = self.detector.corners
        if warped is None:
            return {"kind": "no_board"}
        if save_baseline:
            try:
                self.detector.calibrate_warped(warped, "start")
            except ValueError:
                return {"kind": "low_quality", "reason": "calibration"}
            self._ready = True
            return {"kind": "baseline"}
        if not self._ready or not self.detector.calibrated:
            return {"kind": "uncalibrated", "reason": "capture the starting baseline explicitly first"}
        self.detector.clear_frames()
        self.detector.push_warped(warped)
        decision = self.detector.decide()
        if decision.kind == "move" and decision.move is not None:
            return {
                "kind": "move",
                "source": decision.move.source,
                "destination": decision.move.destination,
                "command": decision.move.command,
                "squares": decision.squares,
                "move": decision.move,
                "confidence": decision.confidence,
                "warped": warped.copy(),
            }
        self.detector.clear_frames()
        if decision.kind == "unchanged":
            return {"kind": "unchanged"}
        return {"kind": "ambiguous", "count": len(decision.squares), "squares": decision.squares, "reason": decision.reason}

    def commit(self, result: dict, *, accepted: bool = False) -> bool:
        """Save a proposed move frame only after explicit legal acceptance."""
        if not accepted:
            return False
        warped = result.get("warped")
        if result.get("kind") == "move" and warped is not None:
            committed = self.detector.commit_baseline(warped)
            self._ready = self._ready or committed
            return committed
        return False

    def draw_overlay(self, frame: np.ndarray, *, show_grid: bool = True, pointer: tuple[int, int] | None = None) -> np.ndarray:
        return draw_board_overlay(frame, self.board_corners, show_grid=show_grid, pointer=pointer)


class CameraWindow:
    """Standalone preview. Calibrate on the starting position, then refresh for a move."""

    def __init__(self, root: tk.Tk, port: str, baud: int) -> None:
        self.root = root
        self.port = port
        self.baud_var = tk.StringVar(value=str(baud))
        self.preview_scale = 1.0
        self.photo: ImageTk.PhotoImage | None = None
        self.last_frame_id = 0
        self.pointer: tuple[int, int] | None = None
        self.show_grid = tk.BooleanVar(value=True)
        self.a1_corner = tk.StringVar(value="أسفل يمين")
        self.files_axis = tk.StringVar(value="أفقي")
        self.detector = OccupancyDetector({"orientation": orientation_text("أسفل يمين", "أفقي")})
        self.pending: str | None = None

        root.title("Chess Arm vision preview")
        root.minsize(760, 640)
        controls = ttk.Frame(root)
        controls.pack(fill="x", padx=10, pady=8)
        ttk.Label(controls, text="Baud").pack(side="left", padx=(4, 2))
        self.baud_combo = ttk.Combobox(
            controls, textvariable=self.baud_var, values=("460800", "230400", "115200"),
            width=9, state="readonly",
        )
        self.baud_combo.pack(side="left", padx=(0, 6))
        self.baud_combo.bind("<<ComboboxSelected>>", self._change_baud)
        ttk.Button(controls, text="Calibrate start", command=lambda: self._request("calibrate")).pack(side="left", padx=4)
        ttk.Button(controls, text="Refresh move", command=lambda: self._request("move")).pack(side="left", padx=4)
        ttk.Checkbutton(controls, text="Grid", variable=self.show_grid).pack(side="left", padx=8)
        self.status_var = tk.StringVar(value=f"COM {port}")
        ttk.Label(root, textvariable=self.status_var).pack(fill="x", padx=12)
        self.image_label = ttk.Label(root)
        self.image_label.pack(fill="both", expand=True, padx=10, pady=10)
        root.after(20, self.refresh)

    def _change_baud(self, _event=None) -> None:
        try:
            baud = int(self.baud_var.get())
        except ValueError:
            self.status_var.set("Choose a supported baud rate")
            return
        self.pending = None
        self.last_frame_id = 0
        start_camera_reader(self.port, baud)
        self.status_var.set(f"Reconnecting to {self.port} at {baud} baud")

    def _request(self, kind: str) -> None:
        self.pending = kind
        self.detector.set_orientation(orientation_text(self.a1_corner.get(), self.files_axis.get()))
        request_camera_frame(replace_pending=True)
        self.status_var.set("Waiting for a frame...")

    def refresh(self) -> None:
        frame, status, frame_id = camera_snapshot()
        if frame is None:
            self.status_var.set(status)
            image = np.zeros((480, 640, 3), dtype=np.uint8)
        else:
            image = orient_camera_frame(frame)
            if frame_id != self.last_frame_id:
                self.last_frame_id = frame_id
                if self.pending:
                    self._consume(image)
                    self.pending = None
            image = draw_board_overlay(image, self.detector.corners, show_grid=self.show_grid.get(), pointer=self.pointer)
        height, width = image.shape[:2]
        max_width = max(320, self.root.winfo_width() - 40)
        self.preview_scale = min(1.0, max_width / width)
        if self.preview_scale < 1:
            image = cv2.resize(image, (int(width * self.preview_scale), int(height * self.preview_scale)))
        self.photo = ImageTk.PhotoImage(Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB)))
        self.image_label.configure(image=self.photo)
        self.root.after(DISPLAY_INTERVAL_MS, self.refresh)

    def _consume(self, oriented: np.ndarray) -> None:
        warped = self.detector.warp(oriented)
        if warped is None:
            self.status_var.set("Board not found")
            vision_log("Rejected: board not found")
            return
        quality_ok, quality_reason = self.detector.inspect_quality(warped, self.detector.baseline_frame)
        if not quality_ok:
            self.status_var.set(f"Frame rejected: {quality_reason}. Baseline preserved.")
            vision_log(f"Rejected: {quality_reason}")
            return
        if self.pending == "calibrate":
            try:
                self.detector.calibrate_warped(warped, "start")
            except ValueError as exc:
                self.status_var.set(str(exc))
                return
            self.status_var.set("Calibrated from ranks 3-6")
            return
        self.detector.clear_frames()
        self.detector.push_warped(warped)
        decision = self.detector.decide()
        self.status_var.set(decision.message)
        if decision.kind == "move" and decision.move is not None:
            self.status_var.set(f"Detected coordinates: {decision.move.uci()}")


def main() -> None:
    parser = argparse.ArgumentParser(description="ESP32-CAM preview for Chess Arm")
    parser.add_argument("--port", default="COM11")
    parser.add_argument("--baud", type=int, default=460800)
    args = parser.parse_args()
    available = ", ".join(port.device for port in list_ports.comports()) or "none"
    print(f"COM ports: {available}")
    start_camera_reader(args.port, args.baud)
    root = tk.Tk()
    CameraWindow(root, args.port, args.baud)
    root.mainloop()


if __name__ == "__main__":
    main()
