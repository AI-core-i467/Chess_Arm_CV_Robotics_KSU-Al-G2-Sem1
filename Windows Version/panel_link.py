"""USB serial bridge for the ESP32 game panel and physical buttons."""

from __future__ import annotations

import queue
import threading
import time

import serial


PANEL_BAUD = 460800
LCD_COLUMNS = 16


def _lcd_line(text: str) -> str:
    """Return one fixed-width, printable ASCII LCD row."""
    printable = "".join(char if 32 <= ord(char) <= 126 else " " for char in str(text))
    return printable[:LCD_COLUMNS].ljust(LCD_COLUMNS)


class GamePanelLink:
    """Keep the panel display fresh and forward button presses to the UI thread."""

    def __init__(self, events: queue.SimpleQueue) -> None:
        self.events = events
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._display = ("CHESS ARM", "PRESS PLAY")

    def set_display(self, line1: str, line2: str) -> None:
        with self._lock:
            self._display = (_lcd_line(line1), _lcd_line(line2))

    def connect(self, port: str) -> None:
        self.disconnect(emit=False)
        self._stop = threading.Event()
        self.events.put(("status", f"Connecting to {port} at {PANEL_BAUD}"))
        self._thread = threading.Thread(
            target=self._run,
            args=(port, self._stop),
            daemon=True,
            name="ChessArm game panel",
        )
        self._thread.start()

    def disconnect(self, *, emit: bool = True) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=0.5)
        self._thread = None
        if emit:
            self.events.put(("status", "Panel disconnected"))

    def _run(self, port: str, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                with serial.Serial(port, PANEL_BAUD, timeout=0.05, write_timeout=1.0) as connection:
                    receive = bytearray()
                    ready = False
                    next_ping = 0.0
                    handshake_started = time.monotonic()
                    handshake_error_reported = False
                    last_display: tuple[str, str] | None = None
                    while not stop.is_set():
                        now = time.monotonic()
                        if not ready and now >= next_ping:
                            connection.write(b"PING\n")
                            connection.flush()
                            next_ping = now + 0.5
                        if ready:
                            with self._lock:
                                display = self._display
                            if display != last_display:
                                payload = f"D|{display[0]}|{display[1]}\n".encode("ascii")
                                connection.write(payload)
                                connection.flush()
                                last_display = display

                        if not ready and not handshake_error_reported and now - handshake_started >= 8.0:
                            self.events.put(("status", "Panel not responding; upload the game panel firmware"))
                            handshake_error_reported = True

                        data = connection.read(128)
                        if data:
                            receive.extend(data)
                        while b"\n" in receive:
                            raw, _, remainder = receive.partition(b"\n")
                            receive = bytearray(remainder)
                            message = raw.decode("ascii", errors="ignore").strip("\r ")
                            if message == "EACK,1":
                                if not ready:
                                    ready = True
                                    self.events.put(("status", f"Panel connected on {port}"))
                            elif message.startswith("BUTTON|"):
                                button = message.partition("|")[2]
                                aliases = {
                                    "REFRESH_CHECK": "REFRESH_CHECK",
                                    "PLAY_STOP": "PLAY_STOP",
                                    "PLAY": "REFRESH_CHECK",
                                    "CHECK": "PLAY_STOP",
                                }
                                action = aliases.get(button)
                                if action is not None:
                                    self.events.put(("button", action))
            except (serial.SerialException, OSError, ValueError) as exc:
                if not stop.is_set():
                    self.events.put(("status", f"Panel connection error: {exc}"))
                    stop.wait(2.0)

