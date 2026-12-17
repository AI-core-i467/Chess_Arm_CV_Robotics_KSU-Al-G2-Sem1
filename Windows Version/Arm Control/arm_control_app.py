#!/usr/bin/env python3
"""Standalone arm calibration, joint control, and square-to-square move tester.

Firmware target: v11  (POSE / SET / CFG CHn / EN CHn / DIS CHn protocol).
Shares arm_protocol.py and arm_control.py with the chess application.
"""

from __future__ import annotations

import json
import math
import queue
import re
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import ttk

import chess
import serial
from serial.tools import list_ports

PROJECT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT_DIR / "config" / "arm.json"
ARM_DIR = Path(__file__).resolve().parent
LOCAL_PATH = ARM_DIR / "arm_control.json"
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from game_panel_link import GamePanelArm  # noqa: E402
from arm_protocol import (  # noqa: E402
    ARM_AXIS_COUNT, ARM_AXIS_NAMES, ARM_BAUD, ARM_FIRMWARE_VERSION,
    format_cfg_command, format_pose_command,
    format_set_channel_command, validate_axis_map, validate_ready_line,
)
from arm_control import (  # noqa: E402
    ArmPlanner, ArmPlanningError, _merge_config, estimate_square_poses,
    load_arm_config, save_arm_config,
)

COLORS = {
    "bg": "#11151b", "panel": "#1b222c", "panel2": "#252e3a",
    "line": "#354253", "text": "#e8eef5", "muted": "#9aa9b9",
    "accent": "#44bba4", "danger": "#713b42",
}


def _initial_angles(axes: list[dict]) -> list[float]:
    return [float(a["home"]) for a in axes]


def available_ports() -> list[str]:
    return [p.device for p in list_ports.comports()]


class ArmControlApp:
    # ------------------------------------------------------------------
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title(f"Actim arm · fw={ARM_FIRMWARE_VERSION} · CH0–CH5")
        self.root.state("zoomed")
        self.root.geometry("1280x900")
        self.root.minsize(820, 700)
        self.root.configure(bg=COLORS["bg"])

        self.ser: serial.Serial | None = None
        self.serial_lock = threading.Lock()
        self.ready = False
        self.enabled_mask = 0
        self._cmd_id = 0
        self.speed_dps = 50.0
        self.updating = False
        self.rx_buffer = bytearray()
        self.next_hello = 0.0
        self.protocol_error = False

        self.arm_config = load_arm_config()
        self.axes = self.arm_config["axes"]
        self.targets = _initial_angles(self.axes)

        self.configured = False       # CFG CHn commands sent and acknowledged
        self.configuring = False      # currently draining cfg_pending queue
        self.cfg_pending: list[str] = []
        self.needs_config_apply = False

        # piece-move test
        self.motion_active = False
        self.home_active = False
        self.home_override = False
        self.motion_cancel = threading.Event()
        self.motion_events: queue.Queue = queue.Queue()
        self.pending_manual_ids: set[int] = set()

        self.controls: list[dict] = []
        self.preview_show_dims = True
        self.preview_show_reach = False
        self.square_cal_window = None
        self.square_cal_canvas = None
        self.square_cal_square = "a8"
        self.square_cal_status_var = None
        self.square_cal_pose_var = None
        self.square_cal_progress_var = None

        self._build()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(20, self._poll_serial)
        self.root.after(30, self._poll_motion_events)

    # ------------------------------------------------------------------ UI
    def _build(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure("TFrame", background=COLORS["bg"])
        style.configure("Card.TFrame", background=COLORS["panel"])
        style.configure("TLabel", background=COLORS["bg"],
                        foreground=COLORS["text"], font=("Segoe UI", 10))
        style.configure("Head.TLabel", background=COLORS["bg"],
                        foreground=COLORS["text"], font=("Segoe UI", 15, "bold"))
        style.configure("Card.TLabel", background=COLORS["panel"],
                        foreground=COLORS["text"], font=("Segoe UI", 10))
        style.configure("Muted.TLabel", background=COLORS["panel"],
                        foreground=COLORS["muted"])
        style.configure("Horizontal.TScale",
                        background=COLORS["panel"], troughcolor=COLORS["panel2"])
        style.configure("TButton", padding=(10, 7), font=("Segoe UI", 10))
        style.configure("Accent.TButton", background=COLORS["accent"],
                        foreground="#081712", font=("Segoe UI", 10, "bold"))
        style.configure("Danger.TButton", background=COLORS["danger"],
                        foreground=COLORS["text"])
        style.map("TButton",
                  background=[("active", COLORS["line"]),
                               ("disabled", COLORS["panel2"])])

        page = ttk.Frame(self.root, padding=14)
        page.pack(fill="both", expand=True)

        # ── top bar ──────────────────────────────────────────────────
        top = ttk.Frame(page, style="Card.TFrame", padding=12)
        top.pack(fill="x")
        ttk.Label(top, text="Actim arm · تحكم مباشر",
                  style="Head.TLabel").pack(side="right", padx=8)
        self.port_var = tk.StringVar(value=self._saved_port())
        self.port_box = ttk.Combobox(
            top, textvariable=self.port_var,
            values=available_ports(), width=12)
        self.port_box.pack(side="left", padx=4)
        ttk.Button(top, text="تحديث المنافذ",
                   command=self._refresh_ports).pack(side="left", padx=4)
        ttk.Button(top, text="معايرة الذراع",
                   command=self._open_calibration).pack(side="left", padx=4)
        ttk.Button(top, text="تركيب الأذرع",
                   command=self._set_assembly_pose).pack(side="left", padx=4)
        ttk.Button(top, text="تعديل HOME",
                   command=self._edit_home_pose).pack(side="left", padx=4)
        self.connect_button = ttk.Button(
            top, text="اتصال", command=self._toggle_connection)
        self.connect_button.pack(side="left", padx=4)
        self.motor_button = ttk.Button(
            top, text="تشغيل المحركات", command=self._toggle_motors)
        self.motor_button.pack(side="left", padx=4)
        self.state_label = ttk.Label(top, text="غير متصل", style="Muted.TLabel")
        self.state_label.pack(side="left", padx=12)

        self.status_var = tk.StringVar(
            value="اتصل بلوحة ESP32 لبدء التحكم.")
        ttk.Label(page, textvariable=self.status_var,
                  anchor="e").pack(fill="x", pady=8)

        # ── speed bar ────────────────────────────────────────────────
        speed_card = ttk.Frame(page, style="Card.TFrame", padding=10)
        speed_card.pack(fill="x", pady=(0, 8))
        ttk.Label(speed_card, text="سرعة الحركة · درجة/ثانية",
                  style="Muted.TLabel").pack(side="right", padx=8)
        self.speed_value_var = tk.StringVar(value=f"{self.speed_dps:.0f}")
        ttk.Label(speed_card, textvariable=self.speed_value_var,
                  style="Muted.TLabel", width=5).pack(side="left", padx=8)
        self.speed_scale = ttk.Scale(
            speed_card, from_=0, to=100, orient="horizontal",
            command=self._on_speed)
        self.speed_scale.set(self.speed_dps)
        self.speed_scale.pack(side="left", fill="x", expand=True, padx=8)

        # ── move test bar ─────────────────────────────────────────────
        move_card = ttk.Frame(page, style="Card.TFrame", padding=10)
        move_card.pack(fill="x", pady=(0, 8))
        ttk.Label(move_card, text="اختبار نقل قطعة",
                  style="Muted.TLabel").pack(side="right", padx=8)
        self.source_var = tk.StringVar()
        self.destination_var = tk.StringVar()
        ttk.Label(move_card, text="من").pack(side="left", padx=(8, 3))
        self.source_box = ttk.Combobox(
            move_card, textvariable=self.source_var,
            values=chess.SQUARE_NAMES, width=5, state="readonly")
        self.source_box.pack(side="left", padx=3)
        ttk.Label(move_card, text="إلى").pack(side="left", padx=(8, 3))
        self.destination_box = ttk.Combobox(
            move_card, textvariable=self.destination_var,
            values=chess.SQUARE_NAMES, width=5, state="readonly")
        self.destination_box.pack(side="left", padx=3)
        self.move_button = ttk.Button(
            move_card, text="حرّك القطعة",
            command=self._start_piece_move)
        self.move_button.pack(side="left", padx=(12, 4))
        self.home_button = ttk.Button(
            move_card, text="رجوع HOME", command=self._start_home)
        self.home_button.pack(side="left", padx=4)
        ttk.Button(
            move_card, text="معايرة الخانات الـ64",
            command=self._open_square_calibrator).pack(side="left", padx=4)
        self.stop_button = ttk.Button(
            move_card, text="إيقاف", style="Danger.TButton",
            command=self._stop_piece_move, state="disabled")
        self.stop_button.pack(side="left", padx=4)
        self.cal_status_var = tk.StringVar(
            value="الحركة متاحة عند الاتصال وتشغيل المحاور الستة؛ تُفحص حدود الحركة لكل طلب.")
        ttk.Label(move_card, textvariable=self.cal_status_var,
                  wraplength=380, justify="right").pack(side="right", padx=8)

        # Workspace coverage bar — always visible.
        ws_bar = ttk.Frame(page, style="Card.TFrame", padding=8)
        ws_bar.pack(fill="x", pady=(0, 6))
        ttk.Label(ws_bar, text="تغطية المساحة:", style="Muted.TLabel").pack(side="right", padx=6)
        self.ws_status_var = tk.StringVar(value="…")
        ttk.Label(ws_bar, textvariable=self.ws_status_var,
                  anchor="e", justify="right").pack(fill="x", padx=6)
        self._refresh_workspace_bar()

        # ── command terminal ──────────────────────────────────────────
        terminal = ttk.Frame(page, style="Card.TFrame", padding=8)
        terminal.pack(fill="x", pady=(0, 6))
        terminal_head = ttk.Frame(terminal, style="Card.TFrame")
        terminal_head.pack(fill="x")
        ttk.Label(terminal_head, text="Terminal · أوامر النقل",
                  style="Muted.TLabel").pack(side="right", padx=5)
        ttk.Label(terminal_head, text="اكتب مثلًا: a1-->c3 ثم Enter",
                  style="Muted.TLabel").pack(side="left", padx=5)
        self.terminal_log = tk.Text(
            terminal, height=3, wrap="word", state="disabled",
            bg="#0b1016", fg=COLORS["text"], insertbackground=COLORS["text"],
            relief="flat", font=("Consolas", 10),
        )
        self.terminal_log.pack(fill="x", pady=(5, 4))
        terminal_input = ttk.Frame(terminal, style="Card.TFrame")
        terminal_input.pack(fill="x")
        self.terminal_command_var = tk.StringVar()
        self.terminal_entry = ttk.Entry(
            terminal_input, textvariable=self.terminal_command_var,
            font=("Consolas", 11), justify="left")
        self.terminal_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.terminal_entry.bind("<Return>", self._submit_terminal_command)
        ttk.Button(terminal_input, text="إرسال",
                   command=self._submit_terminal_command).pack(side="left")
        self._terminal_write("جاهز. صيغة الأمر: a1-->c3")

        # ── slider grid ───────────────────────────────────────────────
        card = ttk.Frame(page, style="Card.TFrame", padding=14)
        card.pack(fill="both", expand=True)
        card.columnconfigure(1, weight=1)
        ttk.Label(card, text="القناة / المفصل",
                  style="Muted.TLabel").grid(row=0, column=0, padx=8, pady=5)
        ttk.Label(card, text="زاوية الهدف (درجة)",
                  style="Muted.TLabel").grid(row=0, column=1, padx=8, pady=5)
        ttk.Label(card, text="قيمة",
                  style="Muted.TLabel").grid(row=0, column=2, padx=8, pady=5)
        ttk.Label(card, text="تشغيل",
                  style="Muted.TLabel").grid(row=0, column=3, padx=8, pady=5)

        for channel in range(ARM_AXIS_COUNT):
            row = channel + 1
            ttk.Label(
                card,
                text=f"CH{channel}  ·  {ARM_AXIS_NAMES[channel]}",
                style="Card.TLabel",
            ).grid(row=row, column=0, sticky="e", padx=8, pady=10)

            axis = self.axes[channel]
            scale = ttk.Scale(
                card,
                from_=float(axis["lo"]), to=float(axis["hi"]),
                orient="horizontal",
                command=lambda v, ch=channel: self._on_scale(ch, v),
            )
            self.updating = True
            scale.set(self.targets[channel])
            self.updating = False
            scale.grid(row=row, column=1, sticky="ew", padx=10, pady=10)
            scale.bind("<ButtonRelease-1>",
                       lambda _e, ch=channel: self._flush_axis(ch))

            value_var = tk.StringVar(value=f"{self.targets[channel]:.1f}")
            ttk.Label(card, textvariable=value_var,
                      style="Muted.TLabel", width=7,
                      anchor="center").grid(row=row, column=2, padx=6)

            torque_button = ttk.Button(
                card, text="تشغيل", width=9,
                command=lambda ch=channel: self._toggle_axis_torque(ch))
            torque_button.grid(row=row, column=3, padx=6)

            self.controls.append({
                "scale": scale,
                "entry": value_var,
                "torque": torque_button,
            })

        preview = ttk.Frame(card, style="Card.TFrame")
        preview.grid(row=0, column=4, rowspan=ARM_AXIS_COUNT + 1,
                     sticky="nsew", padx=(12, 2), pady=4)
        preview_bar = ttk.Frame(preview, style="Card.TFrame")
        preview_bar.pack(fill="x")
        ttk.Label(preview_bar, text="محاكاة الذراع · منظر جانبي",
                  style="Muted.TLabel").pack(side="right", padx=4)
        ttk.Button(preview_bar, text="فتح الرسم مكبّرًا",
                   command=self._open_preview_window).pack(side="left", padx=3)
        self.arm_preview = tk.Canvas(
            preview, width=225, height=275, bg=COLORS["panel2"],
            highlightthickness=0, bd=0,
        )
        self.arm_preview.pack(fill="both", expand=True, pady=(5, 0))
        self.arm_preview.bind("<Configure>", self._refresh_arm_preview)
        self.root.after_idle(self._refresh_arm_preview)

        ttk.Label(
            page,
            text=(
                "كل منزلق يرسل مباشرةً إلى القناة المقابلة: "
                "CH0 → القاعدة، CH1 → الكتف، CH2 → الكوع، "
                "CH3 → دوران الرسغ، CH4 → ميل الرسغ، CH5 → القبضة. "
                "حرّك المنزلق ثم أطلقه لإرسال الأمر."
            ),
            wraplength=880, justify="right",
        ).pack(fill="x", pady=(10, 0))

    # ------------------------------------------------------------------ ports / connection
    def _saved_port(self) -> str:
        try:
            return str(json.loads(
                LOCAL_PATH.read_text(encoding="utf-8")).get("port", "COM8"))
        except (OSError, ValueError, TypeError, AttributeError):
            return "COM8"

    def _save_port(self):
        try:
            LOCAL_PATH.parent.mkdir(parents=True, exist_ok=True)
            LOCAL_PATH.write_text(
                json.dumps({"port": self.port_var.get().strip()}, indent=2),
                encoding="utf-8")
        except OSError:
            pass

    def _refresh_ports(self):
        ports = available_ports()
        self.port_box.configure(values=ports)
        self.status_var.set("المنافذ: " + (", ".join(ports) if ports else "لا توجد لوحة."))

    def _toggle_connection(self):
        if self.motion_active:
            self.status_var.set("أوقف حركة الاختبار قبل الفصل.")
            return
        if self.ser and self.ser.is_open:
            self._disconnect()
        else:
            self._connect()

    def _connect(self):
        port = self.port_var.get().strip()
        if not port:
            self.status_var.set("اختر منفذ COM أولًا.")
            return
        try:
            self.ser = GamePanelArm(port, 460800)
            self.ser.reset_input_buffer()
        except (serial.SerialException, OSError) as exc:
            self.ser = None
            self.status_var.set(f"تعذر فتح {port}: {exc}")
            return
        self.ready = False
        self.enabled_mask = 0
        self.configured = False
        self.configuring = False
        self.protocol_error = False
        self.rx_buffer.clear()
        self.next_hello = 0.0
        self.connect_button.configure(text="فصل")
        self.state_label.configure(text="جارٍ الاتصال…")
        self.status_var.set(f"ينتظر READY fw={ARM_FIRMWARE_VERSION}…")
        self._save_port()

    def _disconnect(self):
        if self.enabled_mask:
            self._send_raw("DIS")
        if self.ser:
            try:
                self.ser.close()
            except (serial.SerialException, OSError):
                pass
        self.ser = None
        self.ready = False
        self.enabled_mask = 0
        self.configured = False
        self.configuring = False
        self.connect_button.configure(text="اتصال")
        self.state_label.configure(text="غير متصل")
        self.status_var.set("تم فصل اللوحة.")
        self._refresh_ui_states()

    def _send_raw(self, command: str, allow_before_ready: bool = False) -> bool:
        if not self.ser or not self.ser.is_open:
            return False
        if not self.ready and not allow_before_ready:
            return False
        try:
            with self.serial_lock:
                self.ser.write((command.strip() + "\n").encode("ascii"))
                self.ser.flush()
            return True
        except (serial.SerialException, OSError, UnicodeEncodeError) as exc:
            self.status_var.set(f"تعذر إرسال الأمر: {exc}")
            self._disconnect()
            return False

    def _next_id(self) -> int:
        self._cmd_id = (self._cmd_id % 2_000_000_000) + 1
        return self._cmd_id

    # ------------------------------------------------------------------ serial polling
    def _poll_serial(self):
        try:
            if self.ser and self.ser.is_open:
                now = time.monotonic()
                if (not self.ready and not self.protocol_error
                        and now >= self.next_hello):
                    self._send_raw("HELLO", allow_before_ready=True)
                    self.next_hello = now + 0.4
                # During a planned move, _run_piece_plan is the sole serial
                # reader so framed ACK/DONE lines cannot be consumed here and
                # discarded by _handle_line().
                if not self.motion_active and self.ser.in_waiting:
                    self.rx_buffer.extend(self.ser.read(self.ser.in_waiting))
                    while b"\n" in self.rx_buffer:
                        raw, _, remain = self.rx_buffer.partition(b"\n")
                        self.rx_buffer = bytearray(remain)
                        line = raw.decode("utf-8", "replace").strip()
                        if line:
                            self._handle_line(line)
                # drain pending CFG commands one per poll tick
                if self.configuring and self.cfg_pending and self.ready:
                    self._send_next_cfg()
        except (serial.SerialException, OSError) as exc:
            self.status_var.set(f"انقطع الاتصال: {exc}")
            self._disconnect()
        self.root.after(20, self._poll_serial)

    def _handle_line(self, line: str):
        parts = line.split()
        if not parts:
            return

        if parts[0] == "READY":
            try:
                info = validate_ready_line(line)
            except Exception as exc:
                self.protocol_error = True
                self.state_label.configure(text="Firmware غير متوافق")
                self.status_var.set(str(exc))
                return
            self.enabled_mask = int(info["enabled"])
            self.ready = True
            full_mask = (1 << ARM_AXIS_COUNT) - 1
            if self.enabled_mask == full_mask:
                self.configured = True
                self.configuring = False
                self.cfg_pending.clear()
                self.state_label.configure(text="متصل · المعايرة المحفوظة · العزم مفعّل 6/6")
                self.status_var.set("تُستخدم معايرة اللوحة المحفوظة؛ المحركات مفعّلة.")
            elif self.enabled_mask:
                self.state_label.configure(
                    text=f"متصل · العزم مفعّل {bin(self.enabled_mask).count('1')}/6")
                self.status_var.set(
                    "حرّر العزم قبل إرسال المعايرة. اضغط «تشغيل المحركات» مرة ثانية.")
            else:
                self.state_label.configure(
                    text=f"متصل · fw={ARM_FIRMWARE_VERSION} · pca={info.get('pca', '?')}")
                if not self.configured and not self.configuring:
                    self.begin_apply_configuration()
            self._refresh_ui_states()

        elif parts[0] == "S" and len(parts) >= 3 + ARM_AXIS_COUNT:
            try:
                self.enabled_mask = int(parts[1])
                angles_now = [float(x) for x in parts[3:3 + ARM_AXIS_COUNT]]
            except ValueError:
                return
            if not self.updating:
                self.updating = True
                for ch, angle in enumerate(angles_now):
                    self.targets[ch] = angle
                    self.controls[ch]["scale"].set(angle)
                    self.controls[ch]["entry"].set(f"{angle:.1f}")
                self.updating = False
                self._refresh_arm_preview()
                self._refresh_square_calibrator()
            self._refresh_ui_states()

        elif parts[0] == "ERR":
            self.status_var.set(f"اللوحة: {line}")

        elif parts[0] == "OK":
            # CFG confirmation: "OK CFG CHn"
            if len(parts) >= 2 and parts[1] == "CFG":
                if self.cfg_pending:
                    self._send_next_cfg()
                elif self.configuring:
                    self.configuring = False
                    self.configured = True
                    self._send_raw("SAVE")
                    self.state_label.configure(text="متصل · المعايرة محملة")
                    self.status_var.set(
                        "تم تحميل حدود القنوات. اضغط «تشغيل المحركات» لتفعيل العزم.")
                    self._refresh_ui_states()
            elif len(parts) >= 2 and parts[1] == "SAVE":
                self.status_var.set("تم حفظ المعايرة في ذاكرة اللوحة.")
            elif len(parts) >= 2 and parts[1] == "EN":
                n = bin(self.enabled_mask).count("1")
                self.status_var.set(
                    f"تم تشغيل العزم ({n}/6). حرّك المنزلق ببطء.")
                self._refresh_ui_states()
            elif len(parts) >= 2 and parts[1] == "DIS":
                self.status_var.set("تم تحرير العزم.")
                self._refresh_ui_states()
            elif len(parts) >= 2 and parts[1] == "RESET":
                self.status_var.set("تم إعادة ضبط اللوحة للقيم الافتراضية.")

        elif parts[0] == "CFG" and len(parts) >= 2 and parts[1].startswith("CH"):
            # Firmware echoes calibration: "CFG CHn us0 us180 lo hi home inv vmax acc"
            pass  # already handled via OK CFG

        # framed ACK / DONE are consumed by the motion thread via readline()

    # ------------------------------------------------------------------ motors
    def _toggle_motors(self):
        if not self.ready:
            self.status_var.set("اتصل باللوحة أولًا.")
            return
        if self.enabled_mask:
            self._send_raw("DIS")
        else:
            if not self.configured:
                self.status_var.set("انتظر تحميل المعايرة أولًا.")
                return
            self._send_raw("EN")
            self.state_label.configure(text="جارٍ تشغيل المحركات…")

    def _toggle_axis_torque(self, channel: int):
        if not self.ready:
            return
        ch_str = f"CH{channel}"
        if self.enabled_mask & (1 << channel):
            self._send_raw(f"DIS {ch_str}")
        else:
            if not self.configured:
                self.status_var.set("حمّل المعايرة أولًا.")
                return
            self._send_raw(f"EN {ch_str}")

    def _refresh_ui_states(self):
        connected = self.ser is not None and self.ser.is_open and self.ready
        self.connect_button.configure(
            text="فصل" if (self.ser and self.ser.is_open) else "اتصال")
        all_on = self.enabled_mask == (1 << ARM_AXIS_COUNT) - 1
        self.motor_button.configure(
            text="إيقاف المحركات" if self.enabled_mask else "تشغيل المحركات",
            state="normal" if connected else "disabled")
        for ch, ctrl in enumerate(self.controls):
            active = bool(self.enabled_mask & (1 << ch))
            ctrl["torque"].configure(text="تحرير" if active else "تشغيل")
            ctrl["scale"].configure(
                state="normal" if connected and active else "disabled")
        motion_ok = connected and self.configured and all_on
        self.move_button.configure(
            state="disabled" if self.motion_active else
            ("normal" if motion_ok else "disabled"))
        self.home_button.configure(state="normal" if connected else "disabled")
        self.stop_button.configure(
            state="normal" if (self.motion_active or self.home_active) else "disabled")

    def _refresh_workspace_bar(self):
        """Update the workspace coverage label from the current arm config."""
        try:
            from arm_control import compute_workspace_coverage
            report = compute_workspace_coverage(self.arm_config)
            if report.get("error"):
                self.ws_status_var.set(f"راجع المعايرة: {report['error']}")
                return
            n = report["reachable_count"]
            u = report["unreachable"]
            reachable = report.get("reachable", [])
            arm_r = report["arm_max_reach_mm"]
            max_r = report["max_radial_mm"]
            text = f"مدى الذراع {arm_r:.0f} مم · أقصى مسافة مطلوبة {max_r:.0f} مم · {n}/64 خانة متاحة للحركة"
            if u:
                text += f"  ·  مستبعدة ({len(u)}): {', '.join(u)}"
            self.ws_status_var.set(text)
            # Keep every square selectable; reachability is checked only when
            # the user requests that particular move.
            values = tuple(chess.SQUARE_NAMES)
            self.source_box.configure(values=values)
            self.destination_box.configure(values=values)
            source = self.source_box.get()
            destination = self.destination_box.get()
            if source not in values:
                self.source_box.set(values[0] if values else "")
            if destination not in values or destination == self.source_box.get():
                fallback = next((square for square in values
                                 if square != self.source_box.get()), "")
                self.destination_box.set(fallback)
        except Exception as exc:
            self.ws_status_var.set(f"تعذّر حساب التغطية: {exc}")


    def begin_apply_configuration(self):
        """Send CFG CHn for each axis sequentially and wait for OK CFG CHn."""
        if not self.ready or self.enabled_mask:
            return
        try:
            validate_axis_map(self.axes)
            self.cfg_pending = [
                format_cfg_command(i, axis) for i, axis in enumerate(self.axes)
            ]
        except (KeyError, ValueError, TypeError) as exc:
            self.status_var.set(f"إعدادات القنوات غير صالحة: {exc}")
            return
        self.configured = False
        self.configuring = True
        self._send_next_cfg()

    def _send_next_cfg(self):
        if not self.configuring:
            return
        if self.cfg_pending:
            command = self.cfg_pending.pop(0)
            self._send_raw(command)
            self.status_var.set("جارٍ تحميل حدود القناة…")
        else:
            # All CFG lines sent; wait for final OK CFG to come back via handle_line
            pass

    # ------------------------------------------------------------------ sliders
    def _on_speed(self, raw):
        self.speed_dps = max(0.0, min(100.0, float(raw)))
        self.speed_value_var.set(f"{self.speed_dps:.0f}")

    def _on_scale(self, channel: int, raw):
        if self.updating:
            return
        self.targets[channel] = float(raw)
        self.controls[channel]["entry"].set(f"{float(raw):.1f}")
        self._refresh_arm_preview()
        self._refresh_square_calibrator()

    def _open_preview_window(self):
        window = tk.Toplevel(self.root)
        window.title("Actim arm · معاينة الحركة 2D")
        window.configure(bg=COLORS["bg"])
        window.state("zoomed")
        window.minsize(900, 600)

        toolbar = ttk.Frame(window, style="Card.TFrame", padding=8)
        toolbar.pack(fill="x", padx=8, pady=8)
        ttk.Label(toolbar, text="معاينة هندسية لحظية · منظر جانبي X–Z",
                  style="Muted.TLabel").pack(side="right", padx=8)
        dims_var = tk.BooleanVar(value=self.preview_show_dims)
        reach_var = tk.BooleanVar(value=self.preview_show_reach)
        ttk.Checkbutton(toolbar, text="أبعاد الوصلات", variable=dims_var,
                        command=lambda: self._refresh_arm_preview(
                            canvas=canvas, show_dims=dims_var.get(),
                            show_reach=reach_var.get())).pack(side="left", padx=4)
        ttk.Checkbutton(toolbar, text="مدى الوصول النظري", variable=reach_var,
                        command=lambda: self._refresh_arm_preview(
                            canvas=canvas, show_dims=dims_var.get(),
                            show_reach=reach_var.get())).pack(side="left", padx=4)
        self.preview_window_status = tk.StringVar(value="")
        ttk.Label(toolbar, textvariable=self.preview_window_status,
                  style="Muted.TLabel").pack(side="left", padx=12)

        canvas = tk.Canvas(window, bg=COLORS["panel2"], highlightthickness=0, bd=0)
        canvas.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        canvas.bind("<Configure>", lambda _e: self._refresh_arm_preview(
            canvas=canvas, show_dims=dims_var.get(), show_reach=reach_var.get()))
        window.bind("<Escape>", lambda _e: window.destroy())
        self.preview_window = window
        self.preview_window_canvas = canvas
        self.preview_window_dims = dims_var
        self.preview_window_reach = reach_var
        self._refresh_arm_preview(canvas=canvas, show_dims=dims_var.get(),
                                  show_reach=reach_var.get())

    def _refresh_arm_preview(self, _event=None, *, canvas=None,
                             show_dims=None, show_reach=None):
        explicit_canvas = canvas is not None
        canvas = canvas or getattr(self, "arm_preview", None)
        if canvas is None:
            return
        if show_dims is None:
            show_dims = self.preview_show_dims
        if show_reach is None:
            show_reach = self.preview_show_reach
        canvas.delete("all")
        width = max(225, canvas.winfo_width())
        height = max(275, canvas.winfo_height())

        def number(key, default, allow_negative=False):
            try:
                value = float(self.arm_config.get(key, default))
                if not math.isfinite(value):
                    return default
                if not allow_negative and value <= 0:
                    return default
                return value
            except (TypeError, ValueError):
                return default

        upper = number("upper_arm_mm", 120.0)
        forearm = number("forearm_mm", 125.0)
        tool = number("tool_length_mm", 50.0)
        base_height = number("base_height_mm", 43.0)
        # Calibration Z is measured from the arm base: a board above the base is positive.
        board_z = number("board_surface_z_mm", 20.0, allow_negative=True)

        def joint_angle(channel):
            axis = self.axes[channel]
            zero = float(axis.get("zero", axis.get("home", 90.0)))
            direction = -1 if int(axis.get("direction", 1)) < 0 else 1
            return math.radians((float(self.targets[channel]) - zero) * direction)

        shoulder = joint_angle(1)
        elbow = joint_angle(2)
        wrist_tilt = joint_angle(4)
        elbow_x = upper * math.cos(shoulder)
        elbow_z = base_height + upper * math.sin(shoulder)
        forearm_angle = shoulder + elbow
        wrist_x = elbow_x + forearm * math.cos(forearm_angle)
        wrist_z = elbow_z + forearm * math.sin(forearm_angle)
        tool_angle = forearm_angle + wrist_tilt
        tip_x = wrist_x + tool * math.cos(tool_angle)
        tip_z = wrist_z + tool * math.sin(tool_angle)

        board_radii = []
        try:
            origin_x = float(self.arm_config.get("board_origin_x_mm", 0.0) or 0.0)
            origin_y = float(self.arm_config.get("board_origin_y_mm", 0.0) or 0.0)
            square = number("square_mm", 22.0)
            file_direction = -1 if int(self.arm_config.get("board_file_direction", 1)) < 0 else 1
            yaw = math.radians(float(self.arm_config.get("board_yaw_deg", 0.0) or 0.0))
            for file_index in (0, 7):
                for rank_index in (0, 7):
                    local_x = file_index * square * file_direction
                    local_y = rank_index * square
                    x = origin_x + local_x * math.cos(yaw) - local_y * math.sin(yaw)
                    y = origin_y + local_x * math.sin(yaw) + local_y * math.cos(yaw)
                    board_radii.append(math.hypot(x, y))
        except (TypeError, ValueError):
            board_radii = []
        board_start = min(board_radii) if board_radii else 0.0
        board_end = max(board_radii) if board_radii else 8.0 * 22.0
        board_side = 1.0

        points = [
            (0.0, 0.0), (0.0, base_height),
            (board_side * elbow_x, elbow_z),
            (board_side * wrist_x, wrist_z),
            (board_side * tip_x, tip_z),
            (board_side * board_start, board_z),
            (board_side * board_end, board_z),
        ]
        min_x = min(point[0] for point in points) - 8.0
        max_x = max(point[0] for point in points) + 8.0
        min_z = min(point[1] for point in points) - 8.0
        max_z = max(point[1] for point in points) + 18.0
        scale = min((width - 28.0) / max(1.0, max_x - min_x),
                    (height - 70.0) / max(1.0, max_z - min_z))
        offset_x = (width - (max_x - min_x) * scale) / 2.0 - min_x * scale
        offset_y = height - 24.0 + min_z * scale

        def screen(point):
            return offset_x + board_side * point[0] * scale, offset_y - point[1] * scale

        board_x0, board_y = screen((board_start, board_z))
        board_x1, _ = screen((board_end, board_z))
        board_depth = max(3.0, 4.0 * scale)
        canvas.create_rectangle(board_x0, board_y, board_x1, board_y + board_depth,
                                fill="#465262", outline="#93a0ae", width=1)
        for index in range(1, 8):
            x = board_x0 + (board_x1 - board_x0) * index / 8.0
            canvas.create_line(x, board_y, x, board_y + board_depth,
                               fill="#8a97a5", width=1)
        canvas.create_text((board_x0 + board_x1) / 2, board_y + board_depth + 7,
                           text="سطح الرقعة", fill=COLORS["muted"],
                           font=("Segoe UI", 8))

        if show_reach:
            outer = upper + forearm + tool
            inner = max(0.0, max(upper, forearm, tool) -
                        (upper + forearm + tool - max(upper, forearm, tool)))
            for radius, dash in ((outer, (5, 4)), (inner, (2, 4))):
                arc_points = [screen((radius * math.cos(i * math.tau / 96),
                                      base_height + radius * math.sin(i * math.tau / 96)))
                              for i in range(97)]
                canvas.create_line(*[coord for point in arc_points for coord in point],
                                   fill="#8d7bd8", dash=dash, width=1,
                                   smooth=True)

        base_pt = screen((0.0, 0.0))
        shoulder_pt = screen((0.0, base_height))
        elbow_pt = screen((elbow_x, elbow_z))
        wrist_pt = screen((wrist_x, wrist_z))
        tip_pt = screen((tip_x, tip_z))
        canvas.create_line(base_pt[0] - 11, base_pt[1], base_pt[0] + 12, base_pt[1],
                           fill="#a7b2bf", width=4)
        canvas.create_line(base_pt[0], base_pt[1], shoulder_pt[0], shoulder_pt[1],
                           fill="#a7b2bf", width=5)
        canvas.create_line(*shoulder_pt, *elbow_pt,
                           fill=COLORS["accent"], width=7, capstyle=tk.ROUND)
        canvas.create_line(*elbow_pt, *wrist_pt,
                           fill="#75a9e8", width=6, capstyle=tk.ROUND)
        canvas.create_line(*wrist_pt, *tip_pt,
                           fill="#e6b66a", width=5, capstyle=tk.ROUND)

        if show_dims:
            for start, end, label, color in (
                    (shoulder_pt, elbow_pt, f"L1 {upper:.0f} mm", COLORS["accent"]),
                    (elbow_pt, wrist_pt, f"L2 {forearm:.0f} mm", "#75a9e8"),
                    (wrist_pt, tip_pt, f"Tool {tool:.0f} mm", "#e6b66a")):
                mid = ((start[0] + end[0]) / 2, (start[1] + end[1]) / 2)
                canvas.create_text(mid[0], mid[1] - 12, text=label,
                                   fill=color, font=("Segoe UI", 9, "bold"),
                                   anchor="s")

        grip_open = number("gripper_open_deg", 115.0)
        grip_closed = number("gripper_closed_deg", 88.0)
        opening = max(0.0, min(1.0, (float(self.targets[5]) - grip_closed) /
                               max(1.0, grip_open - grip_closed)))
        jaw_span = 3.0 + 10.0 * opening
        perpendicular = tool_angle + math.pi / 2.0
        along = tool_angle + math.pi
        for sign in (-1.0, 1.0):
            jaw_base = (tip_x + sign * jaw_span * math.cos(perpendicular),
                        tip_z + sign * jaw_span * math.sin(perpendicular))
            jaw_end = (jaw_base[0] + 17.0 * math.cos(along),
                       jaw_base[1] + 17.0 * math.sin(along))
            canvas.create_line(*screen(jaw_base), *screen(jaw_end),
                               fill="#f0c27a", width=3, capstyle=tk.ROUND)

        for point, label in ((shoulder_pt, "S"), (elbow_pt, "E"), (wrist_pt, "W")):
            canvas.create_oval(point[0] - 6, point[1] - 6,
                               point[0] + 6, point[1] + 6,
                               fill="#f2f4f7", outline=COLORS["bg"], width=1)
            canvas.create_text(point[0] + 9, point[1] - 9, text=label,
                               fill=COLORS["text"], font=("Segoe UI", 8, "bold"))

        canvas.create_text(8, 7, anchor="nw",
                           text=f"CH1 {self.targets[1]:.0f}° · CH2 {self.targets[2]:.0f}°",
                           fill=COLORS["text"], font=("Segoe UI", 8))
        canvas.create_text(8, 21, anchor="nw",
                           text=f"CH4 {self.targets[4]:.0f}° · ميل الرسغ",
                           fill=COLORS["muted"], font=("Segoe UI", 8))
        canvas.create_text(8, 35, anchor="nw",
                           text=f"L1 {upper:.0f} · L2 {forearm:.0f} · W {tool:.0f} mm",
                           fill=COLORS["muted"], font=("Segoe UI", 8))
        if hasattr(self, "preview_window_status") and canvas is getattr(self, "preview_window_canvas", None):
            self.preview_window_status.set(
                f"طرف الماسك: X={tip_x:.1f} mm · Z={tip_z:.1f} mm · "
                f"زاوية الماسك={math.degrees(tool_angle):.1f}°")
        if not explicit_canvas and getattr(self, "preview_window", None):
            if self.preview_window.winfo_exists():
                self._refresh_arm_preview(
                    canvas=self.preview_window_canvas,
                    show_dims=self.preview_window_dims.get(),
                    show_reach=self.preview_window_reach.get())

    def _flush_axis(self, channel: int):
        """Send a SET command for one channel after the slider is released."""
        if not self.ready or not self.configured:
            return
        if not (self.enabled_mask & (1 << channel)):
            # Motor is off: cache angle in firmware without moving
            pass
        axis = self.axes[channel]
        angle = max(float(axis["lo"]),
                    min(float(axis["hi"]), self.targets[channel]))
        cmd_id = self._next_id()
        command = format_set_channel_command(
            cmd_id, channel, angle, max(1.0, self.speed_dps))
        self.pending_manual_ids.add(cmd_id)
        self._send_raw(command)

    def _pose_from_geometry(self, q: list[float]) -> list[float]:
        """Convert [base, shoulder, elbow, wrist-roll, wrist-pitch, gripper] to servos."""
        result = []
        for index, (geo_val, axis) in enumerate(zip(q, self.axes)):
            if index == 3:
                value = float(self.arm_config.get("wrist_rotate_deg", 90.0))
            elif index == 5:
                value = float(self.arm_config.get("gripper_open_deg", 115.0))
            else:
                zero = float(axis.get("zero", axis.get("home", 90.0)))
                direction = -1 if int(axis.get("direction", 1)) < 0 else 1
                offset = float(axis.get("offset", 0.0))
                value = zero + direction * (float(geo_val) + offset)
            lo, hi = float(axis["lo"]), float(axis["hi"])
            if not lo <= value <= hi:
                raise ValueError(
                    f"وضع تركيب الأذرع يحتاج CH{index}={value:.1f}°، "
                    f"خارج الحد الآمن [{lo:.0f}, {hi:.0f}]°. راجع الصفر والاتجاه والحدود.")
            result.append(value)
        return result

    def _apply_pose_to_sliders(self, angles: list[float]) -> None:
        self.updating = True
        for channel, (angle, control) in enumerate(zip(angles, self.controls)):
            self.targets[channel] = float(angle)
            control["scale"].set(float(angle))
            control["entry"].set(f"{float(angle):.1f}")
        self.updating = False
        self._refresh_arm_preview()

    def _set_assembly_pose(self):
        """Set a straight, vertical-up pose for installing/re-indexing the horns."""
        if self.motion_active:
            self.status_var.set("انتظر انتهاء الحركة الحالية قبل وضعية تركيب الأذرع.")
            return
        try:
            # q1=90° is vertical up; q2=q4=0° keep the links collinear.
            angles = self._pose_from_geometry([0.0, 90.0, 0.0, 90.0, 0.0, 115.0])
        except (ValueError, TypeError) as exc:
            self.status_var.set(str(exc))
            return
        self._apply_pose_to_sliders(angles)
        if not self.ready or not self.configured:
            self.status_var.set(
                "وُضعت زوايا التركيب على السلايدرات. اتصل باللوحة وحمّل الإعدادات لإرسالها.")
            return
        sent = True
        for channel in range(ARM_AXIS_COUNT):
            before = len(self.pending_manual_ids)
            self._flush_axis(channel)
            if len(self.pending_manual_ids) == before and (self.enabled_mask & (1 << channel)):
                sent = False
        if sent:
            self.status_var.set(
                "أُرسلت وضعية التركيب: الروابط مستقيمة ورأسية لأعلى، والماسك مفتوح. "
                "تأكد من خلو المسار قبل تشغيل العزم.")

    def _edit_home_pose(self):
        if self.motion_active:
            self.status_var.set("انتظر انتهاء الحركة قبل تعديل HOME.")
            return
        window = tk.Toplevel(self.root)
        window.title("تعديل وضع HOME")
        window.transient(self.root)
        window.resizable(False, False)
        window.configure(bg=COLORS["bg"])
        shell = ttk.Frame(window, padding=14)
        shell.pack(fill="both", expand=True)
        ttk.Label(shell, text="زوايا HOME لكل سيرفو (درجة)",
                  style="Head.TLabel").pack(anchor="e", pady=(0, 8))
        names = ("القاعدة CH0", "الكتف CH1", "الكوع CH2",
                 "دوران الرسغ CH3", "ميل الرسغ CH4", "الماسك CH5")
        home_vars = []
        grid = ttk.Frame(shell, style="Card.TFrame", padding=8)
        grid.pack(fill="x")
        for index, (name, axis) in enumerate(zip(names, self.axes)):
            ttk.Label(grid, text=name, style="Card.TLabel").grid(
                row=index, column=0, sticky="e", padx=6, pady=3)
            var = tk.StringVar(value=f"{float(axis['home']):.1f}")
            home_vars.append(var)
            ttk.Entry(grid, textvariable=var, width=10).grid(
                row=index, column=1, padx=6, pady=3)

        def use_current():
            for var, angle in zip(home_vars, self.targets):
                var.set(f"{float(angle):.1f}")

        def save_home():
            try:
                values = [float(var.get().replace(",", ".")) for var in home_vars]
                for index, (value, axis) in enumerate(zip(values, self.axes)):
                    if not math.isfinite(value) or not float(axis["lo"]) <= value <= float(axis["hi"]):
                        raise ValueError(f"زاوية HOME لـ CH{index} خارج حدود الحركة.")
                candidate = json.loads(json.dumps(self.arm_config))
                for axis, value in zip(candidate["axes"], values):
                    axis["home"] = value
                save_arm_config(candidate)
                self.arm_config = candidate
                self.axes = candidate["axes"]
                self.status_var.set("تم حفظ وضع HOME الجديد.")
                window.destroy()
            except (ValueError, TypeError, OSError) as exc:
                self.status_var.set(f"تعذر حفظ HOME: {exc}")

        actions = ttk.Frame(shell)
        actions.pack(fill="x", pady=(8, 0))
        ttk.Button(actions, text="استخدم وضع السلايدرات الحالي",
                   command=use_current).pack(side="left")
        ttk.Button(actions, text="حفظ HOME",
                   style="Accent.TButton", command=save_home).pack(side="right")
        window.bind("<Return>", lambda _e: save_home())

    # ------------------------------------------------------------------ per-square pose calibration
    @staticmethod
    def _square_calibration_order():
        return [f"{file}{rank}" for rank in range(8, 0, -1) for file in "abcdefgh"]

    def _open_square_calibrator(self):
        if self.square_cal_window is not None and self.square_cal_window.winfo_exists():
            self.square_cal_window.deiconify()
            self.square_cal_window.lift()
            self._refresh_square_calibrator()
            return

        window = tk.Toplevel(self.root)
        self.square_cal_window = window
        window.title("معايرة زوايا خانات الرقعة · 64 خانة")
        window.geometry("760x500")
        window.minsize(680, 460)
        window.configure(bg=COLORS["bg"])
        window.transient(self.root)
        window.protocol("WM_DELETE_WINDOW", self._close_square_calibrator)

        shell = ttk.Frame(window, padding=12)
        shell.pack(fill="both", expand=True)
        ttk.Label(shell, text="تسجيل وضع كل خانة",
                  style="Head.TLabel").pack(anchor="e")
        ttk.Label(
            shell,
            text="اختر الخانة، حرّك المفاصل بالمنزلقات في النافذة الرئيسية، انتظر ثبات الذراع، ثم احفظ الزوايا الست.",
            style="Muted.TLabel", wraplength=710, justify="right",
        ).pack(fill="x", pady=(2, 8))

        body = ttk.Frame(shell, style="Card.TFrame", padding=8)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=0)
        body.columnconfigure(1, weight=1)

        self.square_cal_canvas = tk.Canvas(
            body, width=368, height=368, bg=COLORS["panel2"],
            highlightthickness=0, bd=0)
        self.square_cal_canvas.grid(row=0, column=0, rowspan=2, padx=(0, 12), sticky="n")
        self.square_cal_canvas.bind("<Button-1>", self._square_calibration_click)

        info = ttk.Frame(body, style="Card.TFrame")
        info.grid(row=0, column=1, sticky="new", pady=(8, 0))
        self.square_cal_progress_var = tk.StringVar()
        ttk.Label(info, textvariable=self.square_cal_progress_var,
                  style="Muted.TLabel").pack(anchor="e", pady=(0, 7))
        self.square_cal_status_var = tk.StringVar()
        ttk.Label(info, textvariable=self.square_cal_status_var,
                  style="Card.TLabel", font=("Segoe UI", 13, "bold")).pack(anchor="e")
        self.square_cal_pose_var = tk.StringVar()
        ttk.Label(info, textvariable=self.square_cal_pose_var,
                  style="Muted.TLabel", justify="right", wraplength=330).pack(
                      anchor="e", fill="x", pady=(8, 10))

        nav = ttk.Frame(info, style="Card.TFrame")
        nav.pack(fill="x", pady=3)
        ttk.Button(nav, text="السابق", command=lambda: self._step_square_calibration(-1)).pack(side="right", padx=3)
        ttk.Button(nav, text="التالي", command=lambda: self._step_square_calibration(1)).pack(side="right", padx=3)
        ttk.Button(nav, text="ابدأ من a8", command=lambda: self._select_square_calibration("a8")).pack(side="left", padx=3)

        ttk.Button(
            info, text="حفظ زوايا الوضع الحالي لهذه الخانة",
            style="Accent.TButton", command=self._save_square_calibration_pose,
        ).pack(fill="x", pady=(7, 4))
        ttk.Button(
            info, text="تحريك الذراع للوضع المحفوظ أو المقدّر",
            command=self._move_to_square_calibration_pose,
        ).pack(fill="x", pady=4)
        ttk.Button(
            info, text="مسح معايرة الخانة المحددة",
            command=self._clear_square_calibration_pose,
        ).pack(fill="x", pady=4)
        ttk.Label(
            info,
            text="ترتيب التالي: a8 → b8 → … → h8، ثم a7 → … → h1. الأخضر يدوي، والعنبر تقديري.",
            style="Muted.TLabel", justify="right", wraplength=330,
        ).pack(fill="x", pady=(12, 2))
        self._refresh_square_calibrator()

    def _close_square_calibrator(self):
        window = self.square_cal_window
        self.square_cal_window = None
        self.square_cal_canvas = None
        self.square_cal_status_var = None
        self.square_cal_pose_var = None
        self.square_cal_progress_var = None
        if window is not None and window.winfo_exists():
            window.destroy()

    def _square_calibration_click(self, event):
        cell, left, top = 40, 28, 20
        file_column = (event.x - left) // cell
        row = (event.y - top) // cell
        if 0 <= file_column < 8 and 0 <= row < 8:
            file = "hgfedcba"[file_column]
            rank = 8 - row
            self._select_square_calibration(f"{file}{rank}")

    def _select_square_calibration(self, square):
        if square not in self._square_calibration_order():
            return
        self.square_cal_square = square
        self._refresh_square_calibrator()

    def _step_square_calibration(self, step):
        order = self._square_calibration_order()
        index = order.index(self.square_cal_square) if self.square_cal_square in order else 0
        self.square_cal_square = order[max(0, min(len(order) - 1, index + step))]
        self._refresh_square_calibrator()

    def _refresh_square_calibrator(self):
        canvas = self.square_cal_canvas
        window = self.square_cal_window
        if canvas is None or window is None or not window.winfo_exists():
            return
        canvas.delete("all")
        cell, left, top = 40, 28, 20
        poses = self.arm_config.get("square_poses", {})
        if not isinstance(poses, dict):
            poses = {}
        estimates = self.arm_config.get("square_pose_estimates", {})
        if not isinstance(estimates, dict):
            estimates = {}
        for row in range(8):
            rank = 8 - row
            canvas.create_text(13, top + row * cell + cell / 2,
                               text=str(rank), fill=COLORS["muted"],
                               font=("Segoe UI", 9))
            for column in range(8):
                file = "hgfedcba"[column]
                square = f"{file}{rank}"
                x1, y1 = left + column * cell, top + row * cell
                x2, y2 = x1 + cell, y1 + cell
                if square == self.square_cal_square:
                    fill = COLORS["accent"]
                elif square in poses:
                    fill = "#47765c"
                elif square in estimates:
                    fill = "#b17a36"
                else:
                    fill = "#d9dfcf" if (ord(file) - ord("a") + rank) % 2 else "#637d78"
                canvas.create_rectangle(x1, y1, x2, y2, fill=fill,
                                        outline=COLORS["line"], width=1)
                canvas.create_text((x1 + x2) / 2, (y1 + y2) / 2,
                                   text=square, fill="#10202a",
                                   font=("Segoe UI", 9, "bold"))
        for column, file in enumerate("hgfedcba"):
            canvas.create_text(left + column * cell + cell / 2,
                               top + 8 * cell + 9, text=file,
                               fill=COLORS["muted"], font=("Segoe UI", 9))

        order = self._square_calibration_order()
        current_index = order.index(self.square_cal_square) + 1
        if self.square_cal_progress_var is not None:
            self.square_cal_progress_var.set(
                f"الخانة {current_index}/64 · يدوي {len(poses)} · تقديري {len(estimates)}")
        if self.square_cal_status_var is not None:
            self.square_cal_status_var.set(f"الخانة المحددة: {self.square_cal_square}")
        pose = poses.get(self.square_cal_square)
        estimated = False
        if pose is None:
            pose = estimates.get(self.square_cal_square)
            estimated = pose is not None
        if self.square_cal_pose_var is not None:
            current = " · ".join(f"CH{i}: {float(value):.1f}°"
                                  for i, value in enumerate(self.targets))
            lines = ["الزوايا الحالية: " + current]
            if isinstance(pose, list) and len(pose) == ARM_AXIS_COUNT:
                saved = " · ".join(f"CH{i}: {float(value):.1f}°"
                                   for i, value in enumerate(pose))
                lines.append(("المقدّرة من الخانات القريبة: " if estimated
                              else "المحفوظة يدويًا: ") + saved)
            else:
                lines.append("لا توجد معايرة محفوظة لهذه الخانة.")
            self.square_cal_pose_var.set("\n".join(lines))

    def _save_square_calibration_pose(self):
        full_mask = (1 << ARM_AXIS_COUNT) - 1
        if not self.ready or not self.configured or self.enabled_mask != full_mask:
            self.square_cal_status_var.set("اتصل بالذراع وشغّل المحركات الستة قبل الحفظ.")
            return
        if self.motion_active:
            self.square_cal_status_var.set("انتظر انتهاء الحركة قبل حفظ الزوايا.")
            return
        candidate = json.loads(json.dumps(self.arm_config))
        poses = candidate.get("square_poses", {})
        if not isinstance(poses, dict):
            poses = {}
        poses[self.square_cal_square] = [round(float(angle), 1) for angle in self.targets]
        candidate["square_poses"] = poses
        candidate["square_pose_estimates"] = estimate_square_poses(candidate)
        try:
            save_arm_config(candidate)
        except (OSError, ValueError, TypeError) as exc:
            self.square_cal_status_var.set(f"تعذر حفظ المعايرة: {exc}")
            return
        self.arm_config = candidate
        self.axes = candidate["axes"]
        self._refresh_square_calibrator()
        self.square_cal_status_var.set(f"تم حفظ زوايا {self.square_cal_square} في ملف المعايرة.")
        self._terminal_write(f"تم حفظ وضع الخانة {self.square_cal_square}: " +
                             ", ".join(f"{angle:.1f}" for angle in self.targets))

    def _move_to_square_calibration_pose(self):
        if self.motion_active:
            self.square_cal_status_var.set("انتظر انتهاء الحركة الحالية.")
            return
        poses = self.arm_config.get("square_poses", {})
        estimates = self.arm_config.get("square_pose_estimates", {})
        if not isinstance(poses, dict):
            poses = {}
        if not isinstance(estimates, dict):
            estimates = {}
        pose = poses.get(self.square_cal_square, estimates.get(self.square_cal_square))
        if not isinstance(pose, list) or len(pose) != ARM_AXIS_COUNT:
            self.square_cal_status_var.set("لا توجد زاوية محفوظة أو تقديرية لهذه الخانة.")
            return
        full_mask = (1 << ARM_AXIS_COUNT) - 1
        if not self.ready or not self.configured or self.enabled_mask != full_mask:
            self.square_cal_status_var.set("اتصل بالذراع وشغّل المحركات الستة أولًا.")
            return
        try:
            angles = [float(value) for value in pose]
            for channel, (angle, axis) in enumerate(zip(angles, self.axes)):
                if not math.isfinite(angle) or not float(axis["lo"]) <= angle <= float(axis["hi"]):
                    raise ValueError(f"زاوية CH{channel} المحفوظة خارج حدودها.")
        except (TypeError, ValueError) as exc:
            self.square_cal_status_var.set(str(exc))
            return
        self._start_motion([(angles, 0, True)], "CAL", self.square_cal_square,
                           f"التحرك إلى الوضع المحفوظ للخانة {self.square_cal_square}…")

    def _clear_square_calibration_pose(self):
        candidate = json.loads(json.dumps(self.arm_config))
        poses = candidate.get("square_poses", {})
        if isinstance(poses, dict):
            poses.pop(self.square_cal_square, None)
            candidate["square_poses"] = poses
        candidate["square_pose_estimates"] = estimate_square_poses(candidate)
        try:
            save_arm_config(candidate)
        except (OSError, ValueError, TypeError) as exc:
            self.square_cal_status_var.set(f"تعذر مسح المعايرة: {exc}")
            return
        self.arm_config = candidate
        self._refresh_square_calibrator()
        self.square_cal_status_var.set(f"تم مسح معايرة {self.square_cal_square}.")

    # ------------------------------------------------------------------ calibration window
    def _open_calibration(self):
        if self.motion_active:
            self.status_var.set("انتظر اكتمال حركة الاختبار قبل تعديل المعايرة.")
            return
        window = tk.Toplevel(self.root)
        window.title("Arm & Chessboard Calibration")
        window.geometry("1020x790")
        window.minsize(900, 700)
        window.configure(bg=COLORS["bg"])
        window.transient(self.root)

        shell = ttk.Frame(window, padding=14)
        shell.pack(fill="both", expand=True)
        ttk.Label(shell, text="Arm Calibration", style="Head.TLabel").pack(anchor="w")
        ttk.Label(
            shell,
            text="Distances are in millimeters; angles are in degrees. Leave unmeasured fields blank.",
            wraplength=900, justify="left",
        ).pack(fill="x", pady=(3, 7))

        notebook = ttk.Notebook(shell)
        notebook.pack(fill="both", expand=True, pady=(2, 6))
        geometry_tab = ttk.Frame(notebook, padding=10)
        servo_tab = ttk.Frame(notebook, padding=10)
        notebook.add(geometry_tab, text="Board & Arm Measurements")
        notebook.add(servo_tab, text="Servo Limits & HOME")

        geometry_fields = (
            ("board_origin_x_mm", "a1 center X from base (mm)"),
            ("board_origin_y_mm", "a1 center Y from base (mm)"),
            ("square_mm", "Board square width (mm)"),
            ("board_file_direction", "File direction (+1 normal, -1 reversed)"),
            ("board_surface_z_mm", "Board surface Z (mm; + above base)"),
            ("base_axis_height_mm", "Base rotation axis above ground (mm)"),
            ("base_height_mm", "Shoulder height from base (mm)"),
            ("upper_arm_mm", "Upper arm S→E (mm)"),
            ("forearm_mm", "Elbow → wrist tilt axis (mm)"),
            ("tool_length_mm", "Wrist W to pickup point P (mm)"),
            ("board_yaw_deg", "Board yaw (°; 0° = aligned)"),
            ("approach_height_mm", "Approach height over piece (mm)"),
            ("wrist_rotate_deg", "Wrist rotation CH3 (°)"),
            ("gripper_open_deg", "Gripper open angle (°)"),
            ("gripper_closed_deg", "Gripper closed angle (°)"),
        )
        vars_by_key: dict[str, tk.StringVar] = {}
        g_grid = ttk.Frame(geometry_tab)
        g_grid.pack(fill="x")
        for index, (key, label) in enumerate(geometry_fields):
            current = self.arm_config.get(key)
            ttk.Label(g_grid, text=label).grid(
                row=index // 2, column=(index % 2) * 2,
                sticky="w", padx=(8, 3), pady=3)
            var = tk.StringVar(
                value="" if current is None else str(current))
            vars_by_key[key] = var
            ttk.Entry(g_grid, textvariable=var, width=14).grid(
                row=index // 2, column=(index % 2) * 2 + 1,
                sticky="ew", padx=(3, 8), pady=3)
        g_grid.columnconfigure(1, weight=1)
        g_grid.columnconfigure(3, weight=1)

        guide = ttk.Frame(geometry_tab, style="Card.TFrame", padding=8)
        guide.pack(fill="both", expand=True, pady=(8, 2))
        ttk.Label(guide, text="MEASUREMENT GUIDE · S shoulder · E elbow · W wrist · P pickup point · schematic",
                  style="Muted.TLabel").pack(anchor="w")
        guide_canvas = tk.Canvas(
            guide, height=290, bg=COLORS["panel2"],
            highlightthickness=0, bd=0,
        )
        guide_canvas.pack(fill="x", expand=True, pady=(4, 0))

        def draw_measurement_guide(_event=None):
            canvas = guide_canvas
            canvas.delete("all")
            width = max(760, canvas.winfo_width())

            def measured(key):
                try:
                    raw = vars_by_key[key].get().strip().replace(",", ".")
                    value = float(raw)
                    return value if math.isfinite(value) else None
                except (KeyError, TypeError, ValueError):
                    return None

            def shown(key, suffix=""):
                value = measured(key)
                return "—" if value is None else f"{value:g}{suffix}"

            # Side view: draw measured link lengths to scale and put the board
            # at its actual height above the ground plane.
            side_right = int(width * 0.49)
            canvas.create_text(side_right / 2, 12, text="SIDE VIEW · TO SCALE",
                               fill=COLORS["text"], font=("Segoe UI", 9, "bold"))
            upper = measured("upper_arm_mm") or 119.0
            forearm = measured("forearm_mm") or 125.0
            tool = measured("tool_length_mm") or 125.0
            base_height = measured("base_height_mm") or 42.0
            base_axis_height = measured("base_axis_height_mm") or 58.0
            board_z = measured("board_surface_z_mm")
            board_z = 15.0 - base_axis_height if board_z is None else board_z
            ground_z = -base_axis_height
            approach = measured("approach_height_mm") or 30.0
            board_radial = []
            try:
                origin_x = measured("board_origin_x_mm") or 0.0
                origin_y = measured("board_origin_y_mm") or 0.0
                sq = measured("square_mm") or 22.0
                yaw = math.radians(measured("board_yaw_deg") or 0.0)
                for f in (0, 7):
                    for r in (0, 7):
                        x = origin_x + f * sq * math.cos(yaw) - r * sq * math.sin(yaw)
                        y = origin_y + f * sq * math.sin(yaw) + r * sq * math.cos(yaw)
                        board_radial.append(math.hypot(x, y))
            except (TypeError, ValueError):
                board_radial = [100.0, 300.0]
            board_start = min(board_radial) if board_radial else 0.0
            board_end = max(board_radial) if board_radial else 300.0
            base = (0.0, 0.0)
            shoulder = (0.0, base_height)
            elbow = (0.0, base_height + upper)
            wrist = (0.0, base_height + upper + forearm)
            contact = (0.0, base_height + upper + forearm + tool)
            xmin, xmax = -30.0, max(board_end, 1.0)
            zmin = min(ground_z, board_z) - 15.0
            zmax = max(contact[1], board_z + approach) + 15.0
            plot_left, plot_right = 26.0, side_right - 12.0
            plot_top, plot_bottom = 30.0, 218.0
            scale = min((plot_right - plot_left) / max(1.0, xmax - xmin),
                        (plot_bottom - plot_top) / max(1.0, zmax - zmin))
            x_offset = plot_left - xmin * scale
            y_offset = plot_bottom + zmin * scale

            def side_screen(point):
                return x_offset + point[0] * scale, y_offset - point[1] * scale

            ground_left, ground_y = side_screen((xmin, ground_z))
            ground_right, _ = side_screen((xmax, ground_z))
            canvas.create_line(ground_left, ground_y, ground_right, ground_y,
                               fill="#9aa9b9", dash=(4, 3), width=1)
            canvas.create_text(plot_left + 2, ground_y - 3, text="Земля Z=0",
                               anchor="sw", fill=COLORS["muted"], font=("Segoe UI", 8))
            board_left, board_y = side_screen((board_start, board_z))
            board_right, _ = side_screen((board_end, board_z))
            canvas.create_line(board_left, board_y, board_right, board_y,
                               fill="#d7dee6", width=4)
            canvas.create_line(board_left, board_y + 2, board_right, board_y + 2,
                               fill="#596675", width=1)
            approach_left, approach_y = side_screen((board_start, board_z + approach))
            approach_right, _ = side_screen((board_end, board_z + approach))
            canvas.create_line(approach_left, approach_y, approach_right, approach_y,
                               fill=COLORS["muted"], dash=(4, 3), width=1)

            base_pt, shoulder_pt = side_screen(base), side_screen(shoulder)
            elbow_pt, wrist_pt = side_screen(elbow), side_screen(wrist)
            contact_pt = side_screen(contact)
            canvas.create_line(*base_pt, *shoulder_pt,
                               fill="#a7b2bf", width=5, capstyle=tk.ROUND)
            canvas.create_line(*shoulder_pt, *elbow_pt,
                               fill=COLORS["accent"], width=7, capstyle=tk.ROUND)
            canvas.create_line(*elbow_pt, *wrist_pt,
                               fill="#75a9e8", width=6, capstyle=tk.ROUND)
            canvas.create_line(*wrist_pt, *contact_pt,
                               fill="#e6b66a", width=5, capstyle=tk.ROUND)
            for point, label in ((base_pt, "B"), (shoulder_pt, "S"),
                                 (elbow_pt, "E"), (wrist_pt, "W"),
                                 (contact_pt, "P")):
                canvas.create_oval(point[0] - 5, point[1] - 5,
                                   point[0] + 5, point[1] + 5,
                                   fill="#f2f4f7", outline=COLORS["bg"], width=1)
                canvas.create_text(point[0] + 8, point[1] - 8, text=label,
                                   fill=COLORS["text"], font=("Segoe UI", 8, "bold"))
            canvas.create_text(16, 238,
                               text=(f"S–E {upper:g} · E–W {forearm:g} · W–P {tool:g} mm"),
                               anchor="w", fill=COLORS["text"], font=("Segoe UI", 8))
            canvas.create_text(16, 254,
                               text=(f"محور القاعدة {base_axis_height:g} · الكتف {base_axis_height + base_height:g} mm "
                                     f"· الرقعة {board_z + base_axis_height:g} mm فوق الأرض"),
                               anchor="w", fill=COLORS["text"], font=("Segoe UI", 8))

            # Top view: the origin of X/Y and the center of square a1.
            top_left = side_right + 8
            top_right = width - 12
            canvas.create_text((top_left + top_right) / 2, 12,
                               text="TOP VIEW · BOARD POSITION AND SQUARE SIZE",
                               fill=COLORS["text"], font=("Segoe UI", 9, "bold"))
            plot_left, plot_right = top_left + 8, top_right - 4
            plot_top, plot_bottom = 27.0, 250.0
            ox = measured("board_origin_x_mm") or 0.0
            oy = measured("board_origin_y_mm") or 0.0
            square = measured("square_mm") or 22.0
            file_direction = -1.0 if (measured("board_file_direction") or 1.0) < 0 else 1.0
            yaw = math.radians(measured("board_yaw_deg") or 0.0)
            c_yaw, s_yaw = math.cos(yaw), math.sin(yaw)
            panel_width = top_right - top_left
            x_positive = ox >= 0.0
            y_positive = oy >= 0.0
            origin = (top_left + (28.0 if x_positive else panel_width - 28.0),
                      70.0 if not y_positive else 140.0)
            a1 = (top_left + (165.0 if x_positive else panel_width - 165.0),
                  122.0 if not y_positive else 72.0)
            cell = 10.0

            def board_point(file_index, rank_index):
                local_x = file_index * cell * file_direction
                local_y = rank_index * cell
                return (a1[0] + local_x * c_yaw - local_y * s_yaw,
                        a1[1] - local_x * s_yaw - local_y * c_yaw)

            canvas.create_line(origin[0] - 8, origin[1], origin[0] + 38, origin[1],
                               fill=COLORS["accent"], arrow="last", width=1)
            canvas.create_text(origin[0] + 41, origin[1], text="+X",
                               anchor="w", fill=COLORS["accent"], font=("Segoe UI", 8))
            canvas.create_line(origin[0], origin[1] + 12, origin[0], origin[1] - 34,
                               fill="#e6b66a", arrow="last", width=1)
            canvas.create_text(origin[0], origin[1] - 38, text="+Y",
                               fill="#e6b66a", font=("Segoe UI", 8))
            canvas.create_oval(origin[0] - 5, origin[1] - 5,
                               origin[0] + 5, origin[1] + 5,
                               fill="#a7b2bf", outline="")
            canvas.create_text(origin[0] - 7, origin[1] + 11, text="BASE",
                               anchor="e", fill=COLORS["muted"], font=("Segoe UI", 7))

            for boundary in range(9):
                file_index = boundary - 0.5
                rank_index = boundary - 0.5
                p1, p2 = board_point(file_index, -0.5), board_point(file_index, 7.5)
                p3, p4 = board_point(-0.5, rank_index), board_point(7.5, rank_index)
                canvas.create_line(*p1, *p2, fill="#8291a1", width=1)
                canvas.create_line(*p3, *p4, fill="#8291a1", width=1)
            outline = [board_point(f, r)
                       for f, r in ((-0.5, -0.5), (7.5, -0.5),
                                    (7.5, 7.5), (-0.5, 7.5), (-0.5, -0.5))]
            for first, second in zip(outline, outline[1:]):
                canvas.create_line(*first, *second, fill="#8793a0", width=1)
            canvas.create_oval(a1[0] - 4, a1[1] - 4,
                               a1[0] + 4, a1[1] + 4,
                               fill="#e6b66a", outline="")
            canvas.create_text(a1[0] - 4, a1[1] + 10, text="a1",
                               anchor="e", fill=COLORS["text"], font=("Segoe UI", 8, "bold"))

            b1 = board_point(1.0, 0.0)
            canvas.create_line(*a1, *b1, fill=COLORS["text"], arrow=tk.BOTH, width=1)
            canvas.create_text(top_left + 8, 260,
                               text=(f"a1 offset  X {shown('board_origin_x_mm')} · "
                                     f"Y {shown('board_origin_y_mm')} mm"),
                               anchor="w", fill=COLORS["text"], font=("Segoe UI", 8))
            canvas.create_text(top_left + 8, 276,
                               text=(f"Square {shown('square_mm')} mm · Yaw "
                                     f"{shown('board_yaw_deg')}° · CH3 {shown('wrist_rotate_deg')}°"),
                               anchor="w", fill=COLORS["text"], font=("Segoe UI", 8))

        guide_canvas.bind("<Configure>", draw_measurement_guide)
        for key in ("upper_arm_mm", "forearm_mm", "tool_length_mm", "base_height_mm",
                    "base_axis_height_mm", "board_surface_z_mm", "board_origin_x_mm", "board_origin_y_mm",
                    "square_mm", "board_yaw_deg", "board_file_direction"):
            vars_by_key[key].trace_add("write", draw_measurement_guide)
        self.root.after_idle(draw_measurement_guide)

        ttk.Label(servo_tab, text="Servo Calibration · Channels CH0–CH5",
                  style="Muted.TLabel").pack(anchor="w")
        zero_guide = ttk.Frame(servo_tab, style="Card.TFrame", padding=10)
        zero_guide.pack(fill="x", pady=(6, 8))
        ttk.Label(
            zero_guide,
            text=(
                "طريقة تركيب الصفر لأوسع مجال آمن:\n"
                "1) افصل حمل الذراع، وحرّك سيرفو واحدًا كل مرة إلى منتصف مجاله بأمر 90° "
                "(مع 600–2400 µs يكون المنتصف 1500 µs). لا تدوّر السيرفو بالقوة.\n"
                "2) افصل طاقة السيرفو، ثم أعد تركيب قرص/ذراع السيرفو على الأسنان بحيث يكون "
                "المفصل في مرجع هندسي واضح: القاعدة نحو +X، الكتف أفقي، الكوع مستقيم مع الذراع، "
                "والرسغ مستقيم مع الساعد. اختَر أقرب سنّة تسمح بحركة الجانبين من دون اصطدام.\n"
                "3) أعد التشغيل واختبر كل جهة ببطء وبلا قطعة. سجّل الحد الآمن قبل اصطدام "
                "الميكانيزم بعدة درجات؛ لا تستخدم 0° أو 180° كحد آمن تلقائيًا.\n"
                "4) أدخل Servo Zero كقراءة السيرفو عند المرجع الهندسي، وDirection حسب اتجاه "
                "الحركة. لا تضف 45° لميل تركيب الكتف كإزاحة تخمينية؛ قِس المرجع الفعلي."
            ),
            style="Card.TLabel", wraplength=1000, justify="left",
        ).pack(anchor="w")
        a_grid = ttk.Frame(servo_tab)
        a_grid.pack(fill="x")
        for col, heading in enumerate((
            "Joint", "Pulse @ 0° (µs)", "Pulse @ 180° (µs)",
            "Min (°)", "Max (°)", "Home (°)", "Zero (°)", "Dir. ±1",
        )):
            ttk.Label(a_grid, text=heading).grid(
                row=0, column=col, padx=3, pady=3)
        axis_vars: list[dict[str, tk.StringVar]] = []
        axis_names_en = ("Base", "Shoulder", "Elbow", "Wrist Rotation", "Wrist Tilt", "Gripper")
        for index, axis in enumerate(self.axes):
            ttk.Label(a_grid,
                      text=f"CH{index} · {axis_names_en[index]}").grid(
                row=index + 1, column=0, sticky="w", padx=4)
            row_vars: dict[str, tk.StringVar] = {}
            for col, key in enumerate(
                    ("us0", "us180", "lo", "hi", "home", "zero", "direction"),
                    start=1):
                default = 1 if key == "direction" else 90
                var = tk.StringVar(value=str(axis.get(key, default)))
                ttk.Entry(a_grid, textvariable=var, width=10).grid(
                    row=index + 1, column=col, padx=3, pady=2)
                row_vars[key] = var
            axis_vars.append(row_vars)

        ttk.Label(
            servo_tab,
            text=("Home is the saved startup target. Zero is the servo angle at the joint's "
                  "mechanical zero position. Direction (+1 or -1) sets the sign of joint movement."),
            style="Muted.TLabel", wraplength=950, justify="left",
        ).pack(anchor="w", pady=(8, 0))

        confirmed_var = tk.BooleanVar(
            value=bool(self.arm_config.get("calibration_confirmed")))
        ttk.Checkbutton(
            servo_tab,
            text="I checked each direction and limit at low speed with no load (approval flag for the main chess app).",
            variable=confirmed_var,
        ).pack(anchor="w", pady=(10, 4))

        cal_status_label = ttk.Label(shell, text="", wraplength=900,
                                     justify="left",
                                     foreground=COLORS["danger"])
        cal_status_label.pack(anchor="w", pady=(0, 2))

        # Workspace coverage preview — updates live as fields change.
        ws_frame = ttk.Frame(servo_tab, style="Card.TFrame", padding=8)
        ws_frame.pack(fill="x", pady=(10, 0))
        ttk.Label(ws_frame, text="Arm Workspace Coverage", style="Muted.TLabel").pack(anchor="w")
        ws_label = ttk.Label(ws_frame, text="Enter dimensions to check reachable squares.",
                             wraplength=1000, justify="left")
        ws_label.pack(anchor="w")

        def _refresh_workspace(*_args):
            try:
                candidate = json.loads(json.dumps(self.arm_config))
                for key, var in vars_by_key.items():
                    raw = var.get().strip().replace(",", ".")
                    candidate[key] = None if not raw else float(raw)
                for axis, row_vars in zip(candidate["axes"], axis_vars):
                    for key, var in row_vars.items():
                        raw = var.get().strip().replace(",", ".")
                        try:
                            axis[key] = (int(raw) if key in
                                         ("direction", "us0", "us180") else float(raw))
                        except ValueError:
                            pass
                candidate = _merge_config(candidate)
                from arm_control import compute_workspace_coverage
                report = compute_workspace_coverage(candidate)
                if report.get("error"):
                    ws_label.configure(text=f"Error: {report['error']}", foreground=COLORS["danger"])
                    return
                n = report["reachable_count"]
                u = report["unreachable"]
                arm_r = report["arm_max_reach_mm"]
                max_r = report["max_radial_mm"]
                color = COLORS["accent"] if n == 64 else ("#e0c77b" if n >= 56 else COLORS["danger"])
                text = f"Arm reach: {arm_r:.0f} mm · required: {max_r:.0f} mm · reachable squares: {n}/64 ✓"
                if u:
                    text += f" · Out of reach: {', '.join(u)}"
                ws_label.configure(text=text, foreground=color)
            except Exception:
                pass

        # Trigger workspace refresh when any geometry field changes.
        for var in vars_by_key.values():
            var.trace_add("write", _refresh_workspace)
        _refresh_workspace()

        def _save():
            try:
                candidate = json.loads(json.dumps(self.arm_config))
                home_adjustments = []
                for key, var in vars_by_key.items():
                    raw = var.get().strip().replace(",", ".")
                    candidate[key] = None if not raw else float(raw)
                for axis, row_vars in zip(candidate["axes"], axis_vars):
                    for key, var in row_vars.items():
                        raw = var.get().strip().replace(",", ".")
                        axis[key] = (int(raw) if key in
                                     ("direction", "us0", "us180") else float(raw))
                    lo, hi, home_ = float(axis["lo"]), float(axis["hi"]), float(axis["home"])
                    if not all(math.isfinite(value) for value in (lo, hi, home_)):
                        raise ValueError("Enter finite angle values for each channel.")
                    if not (0 <= lo < hi <= 180):
                        raise ValueError(
                            "Motion limits must satisfy 0° ≤ Min < Max ≤ 180° for each channel.")
                    safe_home = max(lo, min(hi, home_))
                    if safe_home != home_:
                        axis["home"] = safe_home
                        row_vars["home"].set(f"{safe_home:g}")
                        home_adjustments.append(f"CH{axis['channel']}: {safe_home:g}°")
                    if int(axis["direction"]) not in (-1, 1):
                        raise ValueError("Direction must be either +1 or -1.")
                    if not (400 <= int(axis["us0"]) <= 2600
                            and 400 <= int(axis["us180"]) <= 2600
                            and int(axis["us0"]) != int(axis["us180"])):
                        raise ValueError("Pulse values must differ and be between 400 and 2600 µs.")
                candidate["calibration_confirmed"] = bool(confirmed_var.get())
                candidate["move_ms"] = max(8000, int(candidate.get("move_ms", 8000)))
                candidate = _merge_config(candidate)
                validate_axis_map(candidate["axes"])
                if candidate["calibration_confirmed"]:
                    missing = [
                        key for key, _lbl in geometry_fields
                        if candidate.get(key) is None
                        or not math.isfinite(float(candidate[key] or "nan"))
                    ]
                    if missing:
                        raise ValueError(
                            "Enter all board and arm measurements before confirming calibration.")
                    ArmPlanner(candidate).validate()
                save_arm_config(candidate)
                self.arm_config = candidate
                self.axes = candidate["axes"]
                self.configured = False
                self.needs_config_apply = True
                for index, axis in enumerate(self.axes):
                    self.controls[index]["scale"].configure(
                        from_=float(axis["lo"]), to=float(axis["hi"]))
                    target = max(float(axis["lo"]),
                                 min(float(axis["hi"]), self.targets[index]))
                    self.targets[index] = target
                    self.controls[index]["scale"].set(target)
                    self.controls[index]["entry"].set(f"{target:.1f}")
                self._refresh_arm_preview()
                state = ("confirmed" if candidate["calibration_confirmed"]
                         else "saved but not confirmed")
                if home_adjustments:
                    state += " · HOME adjusted to safe limit: " + ", ".join(home_adjustments)
                self.cal_status_var.set(f"Calibration {state}.")
                self._refresh_workspace_bar()
                if self.ready and self.enabled_mask == 0:
                    self.begin_apply_configuration()
                window.destroy()
            except (ValueError, TypeError, ArmPlanningError) as exc:
                cal_status_label.configure(text=str(exc))

        footer = ttk.Frame(shell)
        footer.pack(fill="x", side="bottom", pady=(10, 0))
        ttk.Button(footer, text="Save and Send to Controller",
                   style="Accent.TButton",
                   command=_save).pack(side="right")

    # ------------------------------------------------------------------ piece-move test
    def _terminal_write(self, message: str):
        terminal = getattr(self, "terminal_log", None)
        if terminal is None or not terminal.winfo_exists():
            return
        terminal.configure(state="normal")
        terminal.insert("end", f"{time.strftime('%H:%M:%S')}  {message}\n")
        terminal.see("end")
        terminal.configure(state="disabled")

    def _submit_terminal_command(self, _event=None):
        command = self.terminal_command_var.get().strip().lower()
        if not command:
            return "break"
        self.terminal_command_var.set("")
        match = re.fullmatch(r"([a-h][1-8])\s*-->\s*([a-h][1-8])", command)
        if not match:
            self._terminal_write(
                f"أمر غير معروف: {command!r}. استخدم صيغة خانة-إلى-خانة مثل a1-->c3.")
            return "break"
        source, destination = match.groups()
        if source == destination:
            self._terminal_write("خانة البداية والوصول لازم يكونوا مختلفين.")
            return "break"
        if self.motion_active:
            self._terminal_write("مرفوض: توجد حركة أخرى قيد التنفيذ.")
            return "break"
        self._terminal_write(f"طلب نقل {source} --> {destination}")
        self.source_var.set(source)
        self.destination_var.set(destination)
        was_active = self.motion_active
        self._start_piece_move()
        if self.motion_active and not was_active:
            self._terminal_write(f"بدأ التنفيذ: {source} --> {destination}")
        else:
            self._terminal_write(self.status_var.get())
        return "break"

    def _start_piece_move(self):
        if self.motion_active:
            return
        required_mask = (1 << ARM_AXIS_COUNT) - 1
        if not self.ready or not self.configured or self.enabled_mask != required_mask:
            self.status_var.set("اتصل، حمّل المعايرة، وشغّل كل المحركات أولًا.")
            return
        try:
            src = self.source_var.get().strip().lower()
            dst = self.destination_var.get().strip().lower()
            planning_config = _merge_config(self.arm_config)
            # Arm Control does not gate a move on the approval checkbox;
            # ArmPlanner still validates the actual dimensions and joint limits.
            planning_config["calibration_confirmed"] = True
            steps = ArmPlanner(planning_config).plan_square_move(src, dst)
            home_angles = [float(a["home"]) for a in self.axes]
            full_steps = [(ang, dur, False) for ang, dur in steps]
            full_steps.append((home_angles, 0, True))
        except (ArmPlanningError, ValueError, TypeError) as exc:
            message = str(exc)
            if "بعيدة عن مدى الذراع" in message or "أقرب من الحد الأدنى" in message:
                message = f"الخانة المطلوبة بعيدة أو خارج مدى الذراع: {message}"
            self.status_var.set(message)
            if hasattr(self, "terminal_log"):
                self._terminal_write(f"لم تبدأ الحركة: {message}")
            return
        self._start_motion(full_steps, src, dst,
                           f"اختبار النقل {src} → {dst}…")

    def _start_home(self):
        try:
            home_angles = [float(a["home"]) for a in self.axes]
            for ch, (angle, axis) in enumerate(zip(home_angles, self.axes)):
                if not float(axis["lo"]) <= angle <= float(axis["hi"]):
                    raise ValueError(f"زاوية HOME للقناة CH{ch} خارج حدودها.")
        except (KeyError, ValueError, TypeError) as exc:
            self.status_var.set(f"راجع زوايا HOME: {exc}")
            return

        self.updating = True
        for ch, angle in enumerate(home_angles):
            self.targets[ch] = angle
            self.controls[ch]["scale"].set(angle)
            self.controls[ch]["entry"].set(f"{angle:.1f}")
        self.updating = False
        self._refresh_arm_preview()

        if not self.ready or not self.configured:
            self.status_var.set("تم نقل السلايدرات لـ HOME. اتصل لإرسالها للوحة.")
            return

        if self.motion_active:
            self.home_override = True
            self.motion_cancel.set()
            try:
                with self.serial_lock:
                    self.ser.write(b"STOP\n")
                    self.ser.flush()
            except (serial.SerialException, OSError) as exc:
                self.home_override = False
                self.status_var.set(f"تعذر إيقاف الحركة الحالية: {exc}")
                return

        def send_configured_home():
            if self.motion_active:
                self.root.after(30, send_configured_home)
                return
            self.home_override = False
            self.home_active = True
            self._start_motion(
                [(home_angles, 0, True)], "HOME", "HOME", "الذراع يتحرك إلى وضع HOME المحفوظ…")

        send_configured_home()

    def _start_motion(self, steps, source: str, destination: str, status: str):
        if not self.ser or not self.ser.is_open:
            self.status_var.set("انقطع الاتصال بلوحة الذراع.")
            return
        self.motion_cancel.clear()
        self.motion_active = True
        self.move_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.motor_button.configure(state="disabled")
        self.status_var.set(status)
        threading.Thread(
            target=self._run_piece_plan,
            args=(steps, source, destination),
            daemon=True, name="ArmStudio-move",
        ).start()

    def _run_piece_plan(self, steps, source: str, destination: str):
        previous = list(self.targets)
        try:
            for index, step in enumerate(steps, start=1):
                angles, duration, is_home = (step if len(step) == 3
                                             else (*step, False))
                if self.motion_cancel.is_set():
                    raise RuntimeError("أوقف المستخدم الحركة.")
                if is_home:
                    self.motion_events.put(("home_target", list(angles)))
                speed = max(1.0, float(self.speed_dps))
                max_delta = max(
                    abs(float(a) - float(p))
                    for a, p in zip(angles, previous)) or 1.0
                duration = int(math.ceil(max_delta * 1000.0 / speed))
                cmd_id = self._next_id()
                command = format_pose_command(
                    cmd_id, duration, angles, self.axes)
                if self.motion_cancel.is_set():
                    raise RuntimeError("أوقف المستخدم الحركة.")
                with self.serial_lock:
                    self.ser.write((command + "\n").encode("ascii"))
                    self.ser.flush()
                deadline = time.monotonic() + 15.0
                acked = done = False
                while time.monotonic() < deadline:
                    if self.motion_cancel.is_set():
                        if not self.home_override:
                            with self.serial_lock:
                                self.ser.write(b"STOP\n")
                                self.ser.flush()
                        raise RuntimeError("أوقف المستخدم الحركة.")
                    with self.serial_lock:
                        raw = self.ser.readline()
                    if not raw:
                        time.sleep(0.01)
                        continue
                    line = raw.decode("ascii", "ignore").strip()
                    if line.startswith("ERR "):
                        raise RuntimeError(f"اللوحة: {line}")
                    if line.startswith("DONE 0") or line.startswith("OK STOP"):
                        pass
                    elif line.startswith("S "):
                        parts = line.split()
                        if len(parts) >= ARM_AXIS_COUNT + 3:
                            try:
                                live = [float(v)
                                        for v in parts[3:3 + ARM_AXIS_COUNT]]
                                if not is_home:
                                    self.motion_events.put(("angles", live))
                            except ValueError:
                                pass
                    elif line.startswith(f"ACK,{cmd_id},POSE,"):
                        acked = True
                        try:
                            actual_ms = int(line.rsplit(",", 1)[1])
                        except (IndexError, ValueError):
                            actual_ms = duration
                        deadline = time.monotonic() + max(
                            10.0, actual_ms / 1000.0 + 8.0)
                    elif line == f"DONE,{cmd_id}":
                        done = True
                        break
                if not done:
                    raise TimeoutError(
                        f"انتهت مهلة خطوة {index}/{len(steps)}"
                        + (" بعد التأكيد." if acked else "."))
                if self.home_override:
                    raise RuntimeError("استُبدل المسار بطلب HOME.")
                previous = [float(a) for a in angles]
                if not is_home:
                    self.motion_events.put((
                        "progress", index, len(steps),
                        source, destination, previous))
            self.motion_events.put(("done", source, destination, None))
        except Exception as exc:
            if self.ser and self.ser.is_open and not self.home_override:
                try:
                    with self.serial_lock:
                        self.ser.write(b"STOP\n")
                        self.ser.flush()
                except (serial.SerialException, OSError):
                    pass
            self.motion_events.put(("done", source, destination, str(exc)))

    def _stop_piece_move(self):
        self.motion_cancel.set()
        self.home_active = False
        if self.ser and self.ser.is_open:
            try:
                with self.serial_lock:
                    self.ser.write(b"STOP\n")
                    self.ser.flush()
            except (serial.SerialException, OSError):
                pass
        self.status_var.set("تم إرسال أمر الإيقاف.")

    def _poll_motion_events(self):
        try:
            while True:
                event = self.motion_events.get_nowait()
                kind = event[0]
                if kind == "angles":
                    angles = event[1]
                    self.updating = True
                    for ch, angle in enumerate(angles):
                        self.targets[ch] = angle
                        self.controls[ch]["scale"].set(angle)
                        self.controls[ch]["entry"].set(f"{angle:.1f}")
                    self.updating = False
                    self._refresh_arm_preview()
                    self._refresh_square_calibrator()
                elif kind == "home_target":
                    self.updating = True
                    for ch, angle in enumerate(event[1]):
                        self.targets[ch] = angle
                        self.controls[ch]["scale"].set(angle)
                        self.controls[ch]["entry"].set(f"{angle:.1f}")
                    self.updating = False
                    self._refresh_arm_preview()
                    self._refresh_square_calibrator()
                elif kind == "home_done":
                    self.home_active = False
                    self.home_override = False
                elif kind == "progress":
                    _, step, total, src, dst, _ = event
                    self.status_var.set(
                        f"{src} → {dst}: خطوة {step}/{total}…")
                    self._terminal_write(
                        f"{src} --> {dst}: خطوة {step}/{total}")
                elif kind == "done":
                    _, src, dst, error = event
                    self.motion_active = False
                    self.home_active = False
                    self.home_override = False
                    self.motor_button.configure(state="normal")
                    self.stop_button.configure(state="disabled")
                    if error:
                        self.status_var.set(f"توقفت الحركة: {error}")
                        self._terminal_write(f"فشل التنفيذ: {error}")
                    else:
                        self.status_var.set(
                            f"اكتملت حركة {src} → {dst}.")
                        self._terminal_write(f"اكتمل التنفيذ: {src} --> {dst}")
                    self._refresh_ui_states()
        except queue.Empty:
            pass
        self.root.after(30, self._poll_motion_events)

    # ------------------------------------------------------------------ close
    def _on_close(self):
        self.motion_cancel.set()
        if self.ser and self.ser.is_open:
            try:
                self.ser.write(b"DIS\n")
                self.ser.flush()
                self.ser.close()
            except (serial.SerialException, OSError):
                pass
        self.root.destroy()


def main():
    root = tk.Tk()
    ArmControlApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
