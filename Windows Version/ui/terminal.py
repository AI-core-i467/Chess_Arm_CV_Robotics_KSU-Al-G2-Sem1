"""Shared, filterable application terminal for logs and commands."""

from __future__ import annotations

from collections import deque
import re
import tkinter as tk
from tkinter import ttk
from typing import Callable

from ui.theme import FONT, UI


class UnifiedTerminal(tk.Frame):
    """One terminal view for every page; the app owns command routing."""

    MAX_LINES = 2000
    SOURCES = ("All", "Arm", "Vision", "Camera", "Game", "Stockfish", "Panel", "System", "Input")

    def __init__(self, parent: tk.Misc, on_command: Callable[[str], None]) -> None:
        super().__init__(parent, bg=UI["panel"], height=178)
        self.pack_propagate(False)
        self.on_command = on_command
        self._lines: deque[tuple[str, str]] = deque(maxlen=self.MAX_LINES)
        self.filter_var = tk.StringVar(value="All")

        header = tk.Frame(self, bg=UI["panel"])
        header.pack(fill="x", padx=10, pady=(6, 3))
        tk.Label(header, text="System terminal", bg=UI["panel"], fg=UI["teal"],
                 font=("Segoe UI", 10, "bold")).pack(side="left")
        tk.Label(header, text="Filter", bg=UI["panel"], fg=UI["muted"], font=FONT).pack(side="right", padx=(6, 0))
        ttk.Combobox(header, textvariable=self.filter_var, values=self.SOURCES,
                     state="readonly", width=12).pack(side="right")
        ttk.Button(header, text="Clear", command=self.clear).pack(side="right", padx=6)
        self.filter_var.trace_add("write", lambda *_: self._render())

        output_frame = tk.Frame(self, bg=UI["panel"])
        output_frame.pack(fill="both", expand=True, padx=10)
        scroll = ttk.Scrollbar(output_frame, orient="vertical")
        self.output = tk.Text(
            output_frame, height=4, bg=UI["field"], fg=UI["text"],
            insertbackground=UI["text"], relief="flat", wrap="word",
            font=("Consolas", 9), yscrollcommand=scroll.set,
            highlightthickness=1, highlightbackground=UI["border"],
        )
        scroll.configure(command=self.output.yview)
        scroll.pack(side="right", fill="y")
        self.output.pack(side="left", fill="both", expand=True)
        self.output.configure(state="disabled")

        command_row = tk.Frame(self, bg=UI["panel"])
        command_row.pack(fill="x", padx=10, pady=(4, 7))
        tk.Label(command_row, text=">", bg=UI["panel"], fg=UI["teal"],
                 font=("Consolas", 11, "bold")).pack(side="left", padx=(0, 6))
        self.command_var = tk.StringVar()
        self.command_entry = ttk.Entry(command_row, textvariable=self.command_var)
        self.command_entry.pack(side="left", fill="x", expand=True)
        self.command_entry.bind("<Return>", self._submit)
        ttk.Button(command_row, text="Send", style="Accent.TButton", command=self._submit).pack(side="left", padx=(6, 0))

    def write(self, source: str, line: str) -> None:
        source = self._source_from_line(source, line)
        self._lines.append((source, str(line).rstrip()))
        if self.filter_var.get() in ("All", source):
            self._append(f"[{source}] {line}")

    def clear(self) -> None:
        self._lines.clear()
        self._render()

    def _render(self) -> None:
        selected = self.filter_var.get()
        self.output.configure(state="normal")
        self.output.delete("1.0", "end")
        for source, line in self._lines:
            if selected == "All" or selected == source:
                self.output.insert("end", f"[{source}] {line}\n")
        self.output.see("end")
        self.output.configure(state="disabled")

    def _append(self, text: str) -> None:
        self.output.configure(state="normal")
        self.output.insert("end", text + "\n")
        try:
            line_count = int(self.output.index("end-1c").split(".", 1)[0])
            if line_count > self.MAX_LINES:
                self.output.delete("1.0", "2.0")
        except (tk.TclError, ValueError):
            pass
        self.output.see("end")
        self.output.configure(state="disabled")

    def _submit(self, _event=None):
        command = self.command_var.get().strip()
        self.command_var.set("")
        if command:
            self.on_command(command)
        return "break"

    @classmethod
    def _source_from_line(cls, default: str, line: str) -> str:
        text = str(line).strip()
        if text.startswith("[VISION]"):
            detail = text[len("[VISION]"):].lstrip().lower()
            if detail.startswith(("bridge:", "camera ", "camera:", "jpeg_", "capture_", "frame ")):
                return "Camera"
            return "Vision"
        match = re.match(r"^([A-Za-z][A-Za-z0-9 _-]*)>", text)
        if match:
            label = match.group(1).strip().lower()
            aliases = {
                "vision": "Vision", "camera": "Camera", "arm": "Arm",
                "game": "Game", "stockfish": "Stockfish", "panel": "Panel",
                "system": "System", "input": "Input", "user": "Game",
            }
            if label in aliases:
                return aliases[label]
        return default if default in cls.SOURCES[1:] else "System"
