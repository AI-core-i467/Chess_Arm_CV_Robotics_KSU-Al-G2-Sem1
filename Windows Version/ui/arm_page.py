"""Arm connection, board geometry, and a square-to-square test move."""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from ui.theme import FONT, UI
from ui.widgets import button_row, card, labeled_entry

GEOMETRY_FIELDS = (
    ("board_origin_x_mm", "a1 center X (mm)"),
    ("board_origin_y_mm", "a1 center Y (mm)"),
    ("square_mm", "Square size (mm)"),
    ("board_surface_z_mm", "Board surface Z (mm)"),
    ("base_height_mm", "Shoulder height (mm)"),
    ("upper_arm_mm", "Upper arm (mm)"),
    ("forearm_mm", "Elbow to wrist tilt axis (mm)"),
    ("tool_length_mm", "Gripper length (mm)"),
    ("board_yaw_deg", "Board yaw (deg)"),
    ("approach_height_mm", "Travel height (mm)"),
    ("gripper_open_deg", "Gripper open (deg)"),
    ("gripper_closed_deg", "Gripper closed (deg)"),
    ("move_ms", "Segment time (ms)"),
)


class ArmPage(tk.Frame):
    """Port, geometry, the session enable switch, and test actions."""

    def __init__(self, parent: tk.Misc, app) -> None:
        super().__init__(parent, bg=UI["bg"])
        self.app = app
        self.viewport = tk.Canvas(self, bg=UI["bg"], highlightthickness=0)
        scrollbar = ttk.Scrollbar(self, orient="vertical", command=self.viewport.yview)
        self.viewport.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.viewport.pack(side="left", fill="both", expand=True)
        self.content = tk.Frame(self.viewport, bg=UI["bg"])
        self.viewport_window = self.viewport.create_window((0, 0), window=self.content, anchor="nw")
        self.content.bind("<Configure>", lambda _e: self.viewport.configure(scrollregion=self.viewport.bbox("all")))
        self.viewport.bind("<Configure>", lambda e: self.viewport.itemconfigure(self.viewport_window, width=e.width))
        self.bind_all("<MouseWheel>", self._on_mousewheel, add="+")
        self.content.columnconfigure(0, weight=1)
        self.content.columnconfigure(1, weight=1)
        self.content.rowconfigure(2, weight=1)

        link = card(
            self.content, "Connection",
            "The arm connects at app startup and stays available for manual commands. Connect system in the header to start the camera too; motors stay off until enabled.",
        )
        link.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        ttk.Button(link, text="Stop arm", command=app.stop_arm).pack(side="left", padx=(0, 12))
        self.status = tk.Label(link, text="Connecting to the arm…", bg=UI["panel"], fg=UI["muted"], anchor="w", font=FONT, wraplength=460, justify="left")
        self.status.pack(side="left", fill="x", expand=True, padx=8)
        switches = tk.Frame(link, bg=UI["panel"])
        switches.pack(side="right", padx=(8, 0))
        self.motor_button = ttk.Button(switches, text="Enable motors", command=app.toggle_arm_motors)
        self.motor_button.pack(side="left")
        ttk.Checkbutton(switches, text="Calibration confirmed", variable=app.calibration_confirmed).pack(side="left", padx=12)

        test = card(self.content, "Test a square", "Picks a piece up on one square and sets it down on another. Motors must be on.")
        test.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(0, 8))
        board_controls = tk.Frame(test, bg=UI["panel"])
        board_controls.pack(fill="x")
        self.square_canvas = tk.Canvas(
            board_controls, width=214, height=212, bg=UI["panel"],
            highlightthickness=0, cursor="hand2",
        )
        self.square_canvas.pack(side="left", anchor="n")
        self.square_canvas.bind("<Button-1>", self._select_test_square)
        actions = tk.Frame(board_controls, bg=UI["panel"])
        actions.pack(side="left", fill="y", padx=(10, 0))
        self.pick_status = tk.Label(
            actions, text="Click a source square, then a destination.",
            bg=UI["panel"], fg=UI["muted"], anchor="w", justify="left", wraplength=170,
        )
        self.pick_status.pack(fill="x", pady=(8, 8))
        ttk.Button(actions, text="Move", style="Accent.TButton", command=app.test_square_move).pack(anchor="w")
        ttk.Button(actions, text="Clear squares", command=self.clear_test_squares).pack(anchor="w", pady=(6, 0))
        self._draw_test_board()
        jog = tk.Frame(test, bg=UI["panel"])
        jog.pack(fill="x", pady=(8, 0))
        self.jog_axis = ttk.Combobox(
            jog, textvariable=app.jog_axis, state="readonly", width=22,
            values=("CH0 base", "CH1 shoulder", "CH2 elbow", "CH3 wrist rot", "CH4 wrist tilt", "CH5 gripper"),
        )
        self.jog_axis.pack(side="left")
        ttk.Button(jog, text="-2°", command=lambda: app.jog_arm(-1)).pack(side="left", padx=6)
        ttk.Button(jog, text="+2°", command=lambda: app.jog_arm(1)).pack(side="left")
        ttk.Button(jog, text="Dry-run paths", command=app.dry_run_arm).pack(side="left", padx=8)
        self.jog_status = tk.Label(test, text="Jog is available after the motors are enabled.", bg=UI["panel"], fg=UI["muted"], anchor="w")
        self.jog_status.pack(fill="x", pady=(8, 0))

        controls = card(self.content, "Arm setup & preview", "استخدم تطبيق Arm Control لضبط زوايا المفاصل يدويًا. هذه الصفحة مخصصة لأوامر النقل ومعايرة الرقعة.")
        controls.grid(row=2, column=0, columnspan=2, sticky="nsew", pady=(0, 8))
        top_controls = tk.Frame(controls, bg=UI["panel"])
        top_controls.pack(fill="x")
        ttk.Button(top_controls, text="HOME", command=self._send_home).pack(side="left", padx=4)
        ttk.Button(top_controls, text="تركيب الأذرع", command=self._send_assembly).pack(side="left", padx=4)
        ttk.Button(top_controls, text="تعديل HOME", command=self._edit_home).pack(side="left", padx=4)
        ttk.Button(top_controls, text="معايرة السيرفوهات", command=self._edit_servo_calibration).pack(side="left", padx=4)
        ttk.Button(top_controls, text="تكبير الرسم", command=self._open_preview).pack(side="left", padx=4)
        control_body = tk.Frame(controls, bg=UI["panel"])
        control_body.pack(fill="both", expand=True, pady=(8, 0))
        control_body.columnconfigure(0, weight=1)
        preview_panel = tk.Frame(control_body, bg=UI["panel"])
        preview_panel.grid(row=0, column=0, sticky="nsew")
        tk.Label(preview_panel, text="Live arm preview", bg=UI["panel"], fg=UI["muted"], anchor="w").pack(fill="x")
        self.preview_angles = [float(axis["home"]) for axis in app.arm_config["axes"]]
        self.pose_canvas = tk.Canvas(preview_panel, height=260, bg=UI["panel"], highlightthickness=0)
        self.pose_canvas.pack(fill="both", expand=True, pady=(4, 0))
        self.pose_canvas.bind("<Configure>", lambda _e: self._draw_pose())
        self._draw_pose()
        self.workspace_status = tk.StringVar(value=self._workspace_summary())
        tk.Label(controls, textvariable=self.workspace_status, bg=UI["panel"], fg=UI["muted"], anchor="w", justify="left", wraplength=1050).pack(fill="x", pady=(8, 0))

        geometry = card(
            self.content, "Board geometry",
            "Millimetres from the arm base. Servo limits stay in config/arm.json and Arm Control.",
        )
        geometry.grid(row=3, column=0, columnspan=2, sticky="nsew")
        grid = tk.Frame(geometry, bg=UI["panel"])
        grid.pack(fill="x")
        self.fields: dict[str, tk.StringVar] = {}
        for index, (key, label) in enumerate(GEOMETRY_FIELDS):
            variable = tk.StringVar(value=str(app.arm_config.get(key, "")))
            self.fields[key] = variable
            cell = labeled_entry(grid, label, variable, width=18)
            cell.grid(row=index // 3, column=index % 3, sticky="ew", padx=6, pady=4)
            variable.trace_add("write", lambda *_args: self._draw_pose())
        for column in range(3):
            grid.columnconfigure(column, weight=1)
        actions = button_row(geometry)
        ttk.Button(actions, text="Save geometry", style="Accent.TButton", command=app.save_arm_geometry).pack(side="left")

    def _workspace_summary(self) -> str:
        try:
            from arm_control import compute_workspace_coverage
            report = compute_workspace_coverage(self.app.arm_config)
            if report.get("error"):
                return f"تغطية الرقعة: {report['error']}"
            return (f"تغطية الرقعة: {report['reachable_count']}/64 خانة · "
                    f"أقصى مدى نظري {report['arm_max_reach_mm']:.0f} مم")
        except (KeyError, ValueError, TypeError):
            return "أدخل أبعاد الذراع والرقعة لعرض التغطية المقدرة."

    def _on_mousewheel(self, event):
        if self.winfo_ismapped():
            self.viewport.yview_scroll(int(-event.delta / 120), "units")

    def _send_home(self) -> None:
        self.preview_angles = [float(axis["home"]) for axis in self.app.arm_config["axes"]]
        self._draw_pose()
        self.app.move_arm_pose(self.preview_angles, "HOME")

    def _assembly_angles(self) -> list[float]:
        result = []
        geo = (0.0, 90.0, 0.0, 90.0, 0.0, 115.0)
        for i, (value, axis) in enumerate(zip(geo, self.app.arm_config["axes"])):
            if i == 3:
                value = float(self.app.arm_config.get("wrist_rotate_deg", 90.0))
            elif i == 5:
                value = float(self.app.arm_config.get("gripper_open_deg", 115.0))
            else:
                direction = -1 if int(axis.get("direction", 1)) < 0 else 1
                value = float(axis.get("zero", axis.get("home", 90.0))) + direction * (value + float(axis.get("offset", 0.0)))
            if not float(axis["lo"]) <= value <= float(axis["hi"]):
                raise ValueError(f"زاوية تركيب CH{i}={value:.1f}° خارج حدود السيرفو.")
            result.append(value)
        return result

    def _send_assembly(self) -> None:
        try:
            angles = self._assembly_angles()
        except (ValueError, TypeError) as exc:
            self.set_status(str(exc))
            return
        self.preview_angles = list(angles)
        self._draw_pose()
        self.app.move_arm_pose(angles, "تركيب الأذرع")

    def _edit_home(self) -> None:
        window = tk.Toplevel(self)
        window.title("تعديل HOME")
        window.transient(self.winfo_toplevel())
        vars_ = []
        for i, axis in enumerate(self.app.arm_config["axes"]):
            var = tk.StringVar(value=str(axis["home"]))
            vars_.append(var)
            ttk.Label(window, text=f"CH{i}").grid(row=i, column=0, padx=8, pady=4)
            ttk.Entry(window, textvariable=var, width=10).grid(row=i, column=1, padx=8, pady=4)
        def save():
            try:
                for i, (var, axis) in enumerate(zip(vars_, self.app.arm_config["axes"])):
                    value = float(var.get().replace(",", "."))
                    if not float(axis["lo"]) <= value <= float(axis["hi"]):
                        raise ValueError(f"CH{i} خارج حدوده.")
                    axis["home"] = value
                from arm_control import save_arm_config
                save_arm_config(self.app.arm_config)
                window.destroy()
                self.set_status("تم حفظ زوايا HOME في ملف المعايرة.")
            except (ValueError, OSError) as exc:
                self.set_status(f"تعذر حفظ HOME: {exc}")
        ttk.Button(window, text="استخدم الزوايا الحالية", command=lambda: [v.set(f"{angle:.1f}") for v, angle in zip(vars_, self.preview_angles)]).grid(row=6, column=0, padx=8, pady=8)
        ttk.Button(window, text="حفظ", command=save).grid(row=6, column=1, padx=8, pady=8)

    def _edit_servo_calibration(self) -> None:
        window = tk.Toplevel(self)
        window.title("معايرة السيرفوهات وحدود الحركة")
        window.transient(self.winfo_toplevel())
        window.geometry("860x330")
        keys = ("us0", "us180", "lo", "hi", "home", "zero", "direction", "vmax", "acc")
        labels = ("نبضة 0°", "نبضة 180°", "أدنى زاوية", "أعلى زاوية", "HOME", "الصفر", "الاتجاه ±1", "أقصى سرعة", "التسارع")
        for col, title in enumerate(("المحور", *labels)):
            ttk.Label(window, text=title).grid(row=0, column=col, padx=3, pady=5)
        rows = []
        for i, axis in enumerate(self.app.arm_config["axes"]):
            ttk.Label(window, text=f"CH{i}").grid(row=i+1, column=0, padx=5, pady=4)
            row = {}
            for col, key in enumerate(keys, start=1):
                var = tk.StringVar(value=str(axis.get(key, 0)))
                ttk.Entry(window, textvariable=var, width=9).grid(row=i+1, column=col, padx=2, pady=3)
                row[key] = var
            rows.append(row)
        status = tk.StringVar(value="الزوايا والحدود بالدرجات، والنبضات بالميكروثانية.")
        ttk.Label(window, textvariable=status).grid(row=7, column=0, columnspan=10, sticky="w", padx=8, pady=6)
        def save():
            try:
                for i, (row, axis) in enumerate(zip(rows, self.app.arm_config["axes"])):
                    values = {key: float(var.get().replace(",", ".")) for key, var in row.items()}
                    if not (0 <= values["lo"] < values["hi"] <= 180):
                        raise ValueError(f"حدود CH{i} يجب أن تحقق 0 ≤ أدنى < أعلى ≤ 180.")
                    if not values["lo"] <= values["home"] <= values["hi"]:
                        raise ValueError(f"HOME لمحور CH{i} خارج حدوده.")
                    if values["direction"] not in (-1, 1):
                        raise ValueError(f"اتجاه CH{i} يجب أن يكون 1 أو -1.")
                    axis.update(values)
                from arm_control import save_arm_config
                save_arm_config(self.app.arm_config)
                self.app.arm_config["calibration_confirmed"] = bool(self.app.calibration_confirmed.get())
                save_arm_config(self.app.arm_config)
                self.preview_angles = [float(axis["home"]) for axis in self.app.arm_config["axes"]]
                self._draw_pose()
                self.workspace_status.set(self._workspace_summary())
                if self.app.arm_connected and not self.app.arm_armed:
                    self.app.arm_hardware.configure(self.app._arm_runtime_config())
                status.set("נשמרה הכיול. אם הלוח מחובר והמנועים כבויים, נשלח אליו גם עדכון.")
                window.after(900, window.destroy)
            except (ValueError, TypeError, OSError) as exc:
                status.set(f"لم يتم الحفظ: {exc}")
        ttk.Button(window, text="حفظ وإرسال للوحة", command=save).grid(row=8, column=9, padx=8, pady=8)

    def _open_preview(self) -> None:
        window = tk.Toplevel(self)
        window.title("محاكاة الذراع")
        window.state("zoomed")
        canvas = tk.Canvas(window, bg=UI["panel"], highlightthickness=0)
        canvas.pack(fill="both", expand=True)
        canvas.bind("<Configure>", lambda _e: self._draw_pose(canvas))
        window.bind("<Escape>", lambda _e: window.destroy())
        self._draw_pose(canvas)

    def _draw_pose(self, target_canvas=None) -> None:
        if not hasattr(self, "pose_canvas") and target_canvas is None:
            return
        canvas = target_canvas or self.pose_canvas
        width, height = max(300, canvas.winfo_width()), max(120, canvas.winfo_height())
        canvas.delete("all")
        try:
            l1 = float(self.fields["upper_arm_mm"].get().replace(",", ".")) if hasattr(self, "fields") else float(self.app.arm_config.get("upper_arm_mm", 119))
            l2 = float(self.fields["forearm_mm"].get().replace(",", ".")) if hasattr(self, "fields") else float(self.app.arm_config.get("forearm_mm", 125))
            shoulder = self.app.arm_config["axes"][1]
            elbow_axis = self.app.arm_config["axes"][2]
            q1 = ((self.preview_angles[1] - float(shoulder.get("zero", 0))) /
                  (-1 if int(shoulder.get("direction", 1)) < 0 else 1) - float(shoulder.get("offset", 0)))
            q2 = ((self.preview_angles[2] - float(elbow_axis.get("zero", 40))) /
                  (-1 if int(elbow_axis.get("direction", 1)) < 0 else 1) - float(elbow_axis.get("offset", 0)))
            import math
            origin = (width * .2, height - 14)
            scale = min((width * .65) / max(1, l1 + l2), (height - 20) / max(1, l1 + l2))
            elbow = (origin[0] + l1 * scale * math.cos(math.radians(q1)), origin[1] - l1 * scale * math.sin(math.radians(q1)))
            tip = (elbow[0] + l2 * scale * math.cos(math.radians(q1 + q2)), elbow[1] - l2 * scale * math.sin(math.radians(q1 + q2)))
            canvas.create_line(origin[0], origin[1], elbow[0], elbow[1], fill=UI["teal"], width=8)
            canvas.create_line(elbow[0], elbow[1], tip[0], tip[1], fill=UI["gold"], width=7)
            for x, y in (origin, elbow, tip):
                canvas.create_oval(x-6, y-6, x+6, y+6, fill=UI["text"], outline="")
            canvas.create_line(10, height-8, width-10, height-8, fill=UI["border"])
        except (ValueError, IndexError, TypeError):
            canvas.create_text(width/2, height/2, text="أدخل أطوال الروابط في المعايرة", fill=UI["muted"])

    def set_status(self, text: str) -> None:
        self.status.configure(text=text)

    def add_terminal(self, line: str) -> None:
        self.app.terminal_write("Arm", line)

    def _draw_test_board(self) -> None:
        canvas = self.square_canvas
        canvas.delete("all")
        cell, left, top = 23, 20, 5
        source = self.app.test_from.get().strip().lower()
        destination = self.app.test_to.get().strip().lower()
        for row in range(8):
            rank = 7 - row
            canvas.create_text(9, top + row * cell + cell / 2, text=str(rank + 1),
                               fill=UI["muted"], font=("Segoe UI", 8))
            for file_index in range(8):
                square = f"{chr(ord('h') - file_index)}{rank + 1}"
                x1, y1 = left + file_index * cell, top + row * cell
                x2, y2 = x1 + cell, y1 + cell
                board_file = 7 - file_index
                fill = "#d9dfcf" if (board_file + rank) % 2 else "#637d78"
                if square == source:
                    fill = UI["teal"]
                elif square == destination:
                    fill = UI["gold"]
                canvas.create_rectangle(x1, y1, x2, y2, fill=fill, outline=UI["border"], width=1,
                                        tags=("square", square))
                canvas.create_text((x1 + x2) / 2, (y1 + y2) / 2, text=square,
                                   fill="#10202a" if square in (source, destination) else "#152321",
                                   font=("Segoe UI", 7, "bold"), tags=("square", square))
        for file_index in range(8):
            canvas.create_text(left + file_index * cell + cell / 2, top + 8 * cell + 9,
                               text=chr(ord("h") - file_index), fill=UI["muted"], font=("Segoe UI", 8))

    def _select_test_square(self, event) -> None:
        cell, left, top = 23, 20, 5
        file_index = (event.x - left) // cell
        row = (event.y - top) // cell
        if not (0 <= file_index < 8 and 0 <= row < 8):
            return
        square = f"{chr(ord('h') - file_index)}{8 - row}"
        if not self.app.test_from.get() or self.app.test_to.get():
            self.app.test_from.set(square)
            self.app.test_to.set("")
            self.pick_status.configure(text=f"From: {square}. Click the destination.")
        else:
            self.app.test_to.set(square)
            self.pick_status.configure(text=f"{self.app.test_from.get()} → {square}. Press Move to start.")
        self._draw_test_board()

    def clear_test_squares(self) -> None:
        self.app.test_from.set("")
        self.app.test_to.set("")
        self.pick_status.configure(text="Click a source square, then a destination.")
        self._draw_test_board()

    def set_jog(self, text: str) -> None:
        self.jog_status.configure(text=text)

    def set_motor_label(self, armed: bool) -> None:
        self.motor_button.configure(text="Release motors" if armed else "Enable motors")
