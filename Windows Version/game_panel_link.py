"""Shared USB serial link for the Game Control ESP32 and its camera/arm UARTs."""
from __future__ import annotations

import queue
import threading
import time

import serial


_registry: dict[tuple[str, int], "_PanelPort"] = {}
_registry_lock = threading.Lock()


class _PanelPort:
    def __init__(self, port: str, baud: int):
        self.port = port
        self.baud = baud
        self.serial = serial.Serial(port, baudrate=baud, timeout=0.05, write_timeout=2)
        self.serial.reset_input_buffer()
        self.camera_bytes: queue.Queue[bytes] = queue.Queue()
        self.camera_buffer = bytearray()
        self.arm_lines: queue.Queue[str] = queue.Queue()
        self.other_lines: queue.Queue[bytes] = queue.Queue()
        self.write_lock = threading.Lock()
        self.operation_lock = threading.RLock()
        self.mode_lock = threading.Lock()
        self.camera_mode = False
        self.closed = False
        self.reader = threading.Thread(target=self._read_loop, daemon=True,
                                       name=f"GamePanel-{port}")
        self.reader.start()

    def _read_loop(self):
        line = bytearray()
        state = "text"
        metadata = bytearray()
        payload = bytearray()
        payload_length = 0
        while not self.closed:
            try:
                data = self.serial.read(512)
            except (serial.SerialException, OSError):
                self.closed = True
                try:
                    self.serial.close()
                except Exception:
                    pass
                break
            if not data:
                continue
            for byte in data:
                if state == "payload":
                    payload.append(byte)
                    if len(payload) == payload_length:
                        self.camera_bytes.put(bytes(payload))
                        payload.clear()
                        state = "text"
                    continue
                if state == "metadata":
                    metadata.append(byte)
                    if len(metadata) == 8:
                        self.camera_bytes.put(bytes(metadata))
                        payload_length = int.from_bytes(metadata[:4], "big")
                        metadata.clear()
                        if 0 < payload_length <= 1_200_000:
                            state = "payload"
                        else:
                            state = "text"
                    continue
                if byte == 10:
                    packet = bytes(line).rstrip(b"\r")
                    line.clear()
                    if packet.startswith(b"ARM|"):
                        self.arm_lines.put(packet[4:].decode("ascii", "replace"))
                    else:
                        self.other_lines.put(packet)
                        self.camera_bytes.put(packet + b"\n")
                elif len(line) < 256:
                    line.append(byte)
                    if line == b"ECAM":
                        self.camera_bytes.put(b"ECAM")
                        line.clear()
                        metadata.clear()
                        state = "metadata"
                else:
                    line.clear()

    def write(self, data: bytes):
        with self.write_lock:
            self.serial.write(data)
            self.serial.flush()

    def camera_transaction(self):
        return _CameraTransaction(self)

    def close(self):
        self.closed = True
        try:
            self.serial.close()
        except Exception:
            pass


class _CameraTransaction:
    def __init__(self, link):
        self.link = link

    def __enter__(self):
        self.link.operation_lock.acquire()
        with self.link.mode_lock:
            self.link.camera_mode = True
        self.link._clear_camera()
        return self

    def __exit__(self, *_exc):
        with self.link.mode_lock:
            self.link.camera_mode = False
        self.link.operation_lock.release()


class _Channel:
    def __init__(self, port: str, baud: int):
        self.key = (str(port), int(baud))
        with _registry_lock:
            self.link = _registry.get(self.key)
            if self.link is None or self.link.closed:
                self.link = _PanelPort(*self.key)
                _registry[self.key] = self.link
            self.link.refs = getattr(self.link, "refs", 0) + 1
        self.is_open = True
        self.baudrate = int(baud)
        self.link_ref = self.link

    def close(self):
        if not self.is_open:
            return
        self.is_open = False
        with _registry_lock:
            self.link.refs -= 1
            if self.link.refs <= 0:
                self.link.close()
                if _registry.get(self.key) is self.link:
                    _registry.pop(self.key, None)


class GamePanelCamera(_Channel):
    """Serial-like camera channel; call camera_transaction around probe/capture."""
    def __init__(self, port: str, _camera_uart_baud: int = 460800):
        # This is the Game Control board's USB baud, not the camera UART baud.
        super().__init__(port, 460800)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def reset_input_buffer(self):
        self.link._clear_camera()

    def camera_transaction(self):
        return self.link.camera_transaction()

    @property
    def in_waiting(self):
        return self.link.camera_bytes.qsize()

    def write(self, data: bytes):
        self.link.write(data)

    def flush(self):
        self.link.serial.flush()

    def read(self, size=1):
        size = max(0, int(size))
        deadline = time.monotonic() + 0.06
        while len(self.link.camera_buffer) < size and time.monotonic() < deadline:
            try:
                self.link.camera_buffer.extend(
                    self.link.camera_bytes.get(timeout=max(0.001, deadline-time.monotonic())))
            except queue.Empty:
                break
        count = min(size, len(self.link.camera_buffer))
        result = bytes(self.link.camera_buffer[:count])
        del self.link.camera_buffer[:count]
        return result


class GamePanelArm(_Channel):
    """Serial-like arm channel; prepends ARM| and unwraps tagged replies."""
    def __init__(self, port: str, baud: int = 460800):
        super().__init__(port, baud)
        self._pending = bytearray()

    def reset_input_buffer(self):
        self._pending.clear()
        while True:
            try:
                self.link.arm_lines.get_nowait()
            except queue.Empty:
                return

    @property
    def in_waiting(self):
        return len(self._pending) + sum(len(line) + 1 for line in list(self.link.arm_lines.queue))

    def write(self, data: bytes):
        text = data.decode("ascii", "replace").strip("\r\n")
        with self.link.operation_lock:
            for line in text.splitlines() or [text]:
                self.link.write(("ARM|" + line + "\n").encode("ascii"))

    def flush(self):
        self.link.serial.flush()

    def readline(self):
        if b"\n" in self._pending:
            line, _, rest = self._pending.partition(b"\n")
            self._pending = bytearray(rest)
            return line + b"\n"
        try:
            return (self.link.arm_lines.get(timeout=0.05) + "\n").encode("ascii", "replace")
        except queue.Empty:
            return b""

    def read(self, size=1):
        while len(self._pending) < size:
            try:
                self._pending.extend(
                    (self.link.arm_lines.get_nowait() + "\n").encode("ascii", "replace"))
            except queue.Empty:
                break
        count = min(max(0, int(size)), len(self._pending))
        data = bytes(self._pending[:count])
        del self._pending[:count]
        return data


def _clear_camera(self):
    self.camera_buffer.clear()
    while True:
        try:
            self.camera_bytes.get_nowait()
        except queue.Empty:
            return


_PanelPort._clear_camera = _clear_camera
