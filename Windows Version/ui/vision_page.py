"""Full camera preview and calibration controls."""

from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

import cv2
import numpy as np
from PIL import Image, ImageTk

from ui.occupancy_map import OccupancyMapView
from ui.theme import UI
from ui.widgets import button_row, card


class BoardEdgeSelector(tk.Toplevel):
    """Simple resizable click-to-select editor for the board's four corners."""

    def __init__(self, parent: tk.Misc, bgr: np.ndarray, on_accept) -> None:
        super().__init__(parent)
        self.title("Select board edges")
        self.configure(bg="#101827")
        screen_w, screen_h = self.winfo_screenwidth(), self.winfo_screenheight()
        window_w, window_h = min(1200, screen_w - 40), min(820, screen_h - 80)
        self.geometry(f"{window_w}x{window_h}+{max(0, (screen_w - window_w) // 2)}+{max(0, (screen_h - window_h) // 2)}")
        self.minsize(min(720, screen_w), min(520, screen_h))
        self.transient(parent)
        self.bind("<Escape>", lambda _event: self.destroy())
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.on_accept = on_accept
        self.frame_error: str | None = None
        if isinstance(bgr, np.ndarray) and bgr.ndim == 3 and bgr.shape[0] > 0 and bgr.shape[1] > 0 and bgr.shape[2] >= 3:
            self.frame = bgr[:, :, :3].copy()
        else:
            self.frame = np.zeros((480, 640, 3), dtype=np.uint8)
            self.frame_error = "No valid camera frame was received. Close this window and reconnect the camera."
        self.height, self.width = self.frame.shape[:2]
        self.points: list[tuple[int, int] | None] = [None] * 4
        self.vars = [(tk.StringVar(), tk.StringVar()) for _ in range(4)]
        self._render_after = None
        self._scale = 1.0
        self._offset_x = self._offset_y = 0.0
        self._photo = None

        header = tk.Frame(self, bg="#101827", padx=12, pady=8)
        header.pack(fill="x")
        tk.Label(
            header,
            text="اضغط زوايا الرقعة بالترتيب: أعلى اليسار، أعلى اليمين، أسفل اليمين، أسفل اليسار.",
            bg="#101827", fg="white", anchor="w", wraplength=1100,
        ).pack(fill="x")

        coords = tk.Frame(self, bg="#101827", padx=12, pady=0)
        coords.pack(fill="x", pady=(0, 6))
        for idx, (x_var, y_var) in enumerate(self.vars, start=1):
            group = tk.Frame(coords, bg="#101827")
            group.pack(side="left", padx=(0, 12))
            tk.Label(group, text=f"P{idx} X", bg="#101827", fg="#b8c3d5").pack(side="left")
            ttk.Entry(group, textvariable=x_var, width=7).pack(side="left", padx=(3, 5))
            tk.Label(group, text="Y", bg="#101827", fg="#b8c3d5").pack(side="left")
            ttk.Entry(group, textvariable=y_var, width=7).pack(side="left", padx=(3, 0))
            x_var.trace_add("write", lambda *_args, i=idx - 1: self._entry_changed(i))
            y_var.trace_add("write", lambda *_args, i=idx - 1: self._entry_changed(i))

        actions = tk.Frame(self, bg="#101827", padx=12, pady=0)
        actions.pack(fill="x", pady=(0, 6))
        ttk.Button(actions, text="Clear", command=self.clear_points).pack(side="right", padx=4)
        ttk.Button(actions, text="Cancel", command=self.destroy).pack(side="right", padx=4)
        ttk.Button(actions, text="Use edges", command=self.accept).pack(side="right", padx=4)
        initial_status = self.frame_error or f"Frame {self.width}×{self.height} · Click the four corners in order"
        self.status = tk.Label(self, text=initial_status, bg="#101827", fg="#35d0c1", anchor="w", padx=12, pady=4)
        self.status.pack(fill="x")

        self.image_area = tk.Frame(self, bg="#080d16")
        self.image_area.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.image = tk.Label(self.image_area, bg="#080d16", fg="white", text="Preparing camera frame…", cursor="crosshair")
        self.image.pack(fill="both", expand=True)
        self.image.bind("<Configure>", self._schedule_render)
        self.image.bind("<Motion>", self._show_xy)
        self.image.bind("<Button-1>", self._click)
        self.deiconify()
        self.lift()
        self.focus_force()
        self.after_idle(self._render)

    def _schedule_render(self, _event=None) -> None:
        if self._render_after:
            self.after_cancel(self._render_after)
        self._render_after = self.after(40, self._render)

    def _render(self) -> None:
        self._render_after = None
        try:
            widget_w = max(1, self.image.winfo_width())
            widget_h = max(1, self.image.winfo_height())
            self._scale = min(widget_w / self.width, widget_h / self.height)
            render_w = max(1, int(self.width * self._scale))
            render_h = max(1, int(self.height * self._scale))
            self._offset_x = (widget_w - render_w) / 2
            self._offset_y = (widget_h - render_h) / 2

            preview = self.frame.copy()
            known = [(i, point) for i, point in enumerate(self.points) if point is not None]
            if len(known) >= 2:
                for (_, a), (_, b) in zip(known, known[1:] + known[:1]):
                    cv2.line(preview, a, b, (39, 216, 197), 2, cv2.LINE_AA)
            for index, point in known:
                cv2.circle(preview, point, 8, (255, 204, 67), -1, cv2.LINE_AA)
                cv2.circle(preview, point, 8, (16, 24, 39), 2, cv2.LINE_AA)
                cv2.putText(preview, f"P{index + 1}", (point[0] + 10, point[1] - 10), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2, cv2.LINE_AA)
            rgb = cv2.cvtColor(preview, cv2.COLOR_BGR2RGB)
            resized = cv2.resize(rgb, (render_w, render_h), interpolation=cv2.INTER_AREA if self._scale < 1 else cv2.INTER_LINEAR)
            self._photo = ImageTk.PhotoImage(Image.fromarray(resized))
            self.image.configure(image=self._photo, text="")
            if self.frame_error:
                self.status.configure(text=self.frame_error)
        except Exception as exc:
            self._photo = None
            self.image.configure(image="", text=f"Could not display the camera frame: {exc}")
            self.status.configure(text="Display error — close this window and check the camera frame.")

    def _image_xy(self, event) -> tuple[int, int] | None:
        if self.frame_error:
            return None
        x = (event.x - self._offset_x) / max(self._scale, 1e-9)
        y = (event.y - self._offset_y) / max(self._scale, 1e-9)
        if not (0 <= x < self.width and 0 <= y < self.height):
            return None
        return min(self.width - 1, int(x)), min(self.height - 1, int(y))

    def _show_xy(self, event) -> None:
        point = self._image_xy(event)
        if point:
            self.status.configure(text=f"X: {point[0]}   Y: {point[1]} · Click the four corners in order")

    def _click(self, event) -> None:
        point = self._image_xy(event)
        if point is None:
            return
        try:
            index = next(i for i, value in enumerate(self.points) if value is None)
        except StopIteration:
            index = 0
        self.points[index] = point
        self.vars[index][0].set(str(point[0]))
        self.vars[index][1].set(str(point[1]))
        next_point = next((i + 1 for i, value in enumerate(self.points) if value is None), None)
        self.status.configure(text=f"Point P{index + 1} set at X={point[0]}, Y={point[1]}" if next_point else "Four points selected · Press Use edges")
        self._render()

    def _entry_changed(self, index: int) -> None:
        x_text, y_text = (var.get().strip() for var in self.vars[index])
        if not x_text and not y_text:
            self.points[index] = None
        elif x_text.isdigit() and y_text.isdigit():
            x, y = int(x_text), int(y_text)
            self.points[index] = (x, y) if x < self.width and y < self.height else None
        else:
            self.points[index] = None
        self._schedule_render()

    def clear_points(self) -> None:
        self.points = [None] * 4
        for x_var, y_var in self.vars:
            x_var.set("")
            y_var.set("")
        self.status.configure(text="Click the four board corners in order")
        self._render()

    def accept(self) -> None:
        if self.frame_error:
            messagebox.showerror("Board edges", self.frame_error, parent=self)
            return
        if any(point is None for point in self.points):
            messagebox.showerror("Board edges", "حدد النقاط الأربع أو أدخل إحداثياتها كاملة.", parent=self)
            return
        try:
            self.on_accept(np.asarray(self.points, dtype=np.float32))
        except (ValueError, cv2.error) as exc:
            messagebox.showerror("Board edges", str(exc), parent=self)
            return
        self.destroy()


class VisionPage(tk.Frame):
    """Full camera preview on the left; settings on the right."""

    def __init__(self, parent: tk.Misc, app) -> None:
        super().__init__(parent, bg=UI["bg"])
        self.app = app
        self._photo: ImageTk.PhotoImage | None = None
        self.columnconfigure(0, weight=3)
        self.columnconfigure(1, weight=2)
        self.rowconfigure(0, weight=1)

        preview = card(self, "Camera", "Full camera frame with the board outline and 8×8 grid.")
        self.preview = preview
        preview.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        self.image = tk.Label(preview, bg=UI["field"], text="No frame yet")
        self.image.pack(fill="both", expand=True)

        side = tk.Frame(self, bg=UI["bg"])
        self.side = side
        side.grid(row=0, column=1, sticky="nsew")

        link = card(side, "Serial", "ESP32 bridge USB connection: fixed at 460800 baud.")
        link.pack(fill="x", pady=(0, 8))
        ports = tk.Frame(link, bg=UI["panel"])
        ports.pack(fill="x")
        self.port = ttk.Combobox(ports, textvariable=app.vision_port, width=12)
        self.port.pack(side="left")
        app.vision_baud.set("460800")
        self.baud = ttk.Combobox(ports, textvariable=app.vision_baud, values=("460800",), width=10, state="readonly")
        self.baud.pack(side="left", padx=6)
        ttk.Button(ports, text="Ports", command=app.refresh_vision_ports).pack(side="left", padx=4)
        tk.Label(ports, text="Use Connect system in the app header", bg=UI["panel"], fg=UI["muted"]).pack(side="left", padx=8)
        self.camera_status = tk.Label(link, text="Camera disconnected", bg=UI["panel"], fg=UI["muted"], anchor="w")
        self.camera_status.pack(fill="x", pady=(8, 0))

        occupancy = card(side, "Occupancy 8×8", "Green: match · red: different · amber: uncertain.")
        occupancy.pack(fill="x", pady=(0, 8))
        self.occupancy_map = OccupancyMapView(occupancy)
        self.occupancy_map.pack(fill="x")

        orient = card(side, "Orientation", "a1 corner and file axis name the squares. Mirror and flip correct the camera mount.")
        orient.pack(fill="x", pady=(0, 8))
        row = tk.Frame(orient, bg=UI["panel"])
        row.pack(fill="x")
        ttk.Combobox(row, textvariable=app.a1_corner, values=app.corner_options, state="readonly", width=12).pack(side="left")
        ttk.Combobox(row, textvariable=app.files_axis, values=app.axis_options, state="readonly", width=10).pack(side="left", padx=6)
        ttk.Combobox(row, textvariable=app.rotate_var, values=("0", "90", "180", "270"), state="readonly", width=5).pack(side="left")
        flags = tk.Frame(orient, bg=UI["panel"])
        flags.pack(fill="x", pady=(6, 0))
        ttk.Checkbutton(flags, text="Mirror", variable=app.mirror_var, command=app.save_vision_settings).pack(side="left")
        ttk.Checkbutton(flags, text="Flip", variable=app.flip_var, command=app.save_vision_settings).pack(side="left", padx=8)
        ttk.Checkbutton(flags, text="Grid", variable=app.show_grid, command=app.save_vision_settings).pack(side="left")
        ttk.Checkbutton(flags, text="Debug scores", variable=app.debug_var, command=app.save_vision_settings).pack(side="left", padx=8)
        tk.Label(
            orient,
            text="Automatic camera verification runs after Stockfish's arm move returns HOME.",
            bg=UI["panel"], fg=UI["muted"], anchor="w", wraplength=620,
        ).pack(anchor="w", pady=(6, 0))

        actions = button_row(orient)
        ttk.Button(actions, text="Select edges manually", command=app.request_manual_edges).pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="Auto detect edges", command=app.request_auto_edges).pack(side="left", padx=(0, 6))

    def open_edge_selector(self, bgr: np.ndarray, on_accept) -> None:
        self._edge_selector = BoardEdgeSelector(self.winfo_toplevel(), bgr, on_accept)

    def set_status(self, text: str) -> None:
        self.camera_status.configure(text=text)

    def receive_move_result(self, command: str, accepted: bool) -> None:
        if accepted:
            message = f"Game accepted {command}; Vision was notified."
        else:
            message = f"Game rejected {command}; previous baseline retained. Correct the board before retrying."
        self.set_status(message)
        self.add_log(f"Game> {message}")

    def show_frame(self, bgr: np.ndarray) -> None:
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        height, width = rgb.shape[:2]
        max_width, max_height = 760, 520
        scale = min(max_width / max(width, 1), max_height / max(height, 1), 1.0)
        if scale < 1:
            rgb = cv2.resize(rgb, (max(1, int(width * scale)), max(1, int(height * scale))), interpolation=cv2.INTER_AREA)
        self._photo = ImageTk.PhotoImage(Image.fromarray(rgb))
        self.image.configure(image=self._photo, text="")

    def update_occupancy_map(self, observed, expected) -> None:
        self.occupancy_map.update_grids(observed, expected)

    def add_log(self, line: str) -> None:
        self.app.terminal_write("Vision", line)
