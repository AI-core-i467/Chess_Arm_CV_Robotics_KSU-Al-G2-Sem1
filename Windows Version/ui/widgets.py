"""Small layout helpers shared by the three pages."""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from ui.theme import FONT, FONT_BOLD, UI


def card(parent: tk.Misc, title: str, subtitle: str = "") -> tk.Frame:
    """A padded panel with a title, used as a section on every page."""
    frame = tk.Frame(
        parent, bg=UI["panel"], padx=14, pady=12,
        highlightthickness=1, highlightbackground=UI["border"],
    )
    tk.Label(frame, text=title, bg=UI["panel"], fg=UI["teal"], font=("Segoe UI", 12, "bold"), anchor="w").pack(fill="x")
    if subtitle:
        tk.Label(
            frame, text=subtitle, bg=UI["panel"], fg=UI["muted"], font=FONT,
            anchor="w", justify="left", wraplength=520,
        ).pack(fill="x", pady=(2, 8))
    return frame


def labeled_entry(parent: tk.Misc, label: str, variable: tk.Variable, width: int = 16) -> tk.Frame:
    """A frame with a caption above an entry. The caller places the frame."""
    cell = tk.Frame(parent, bg=UI["panel"])
    tk.Label(cell, text=label, bg=UI["panel"], fg=UI["muted"], font=("Segoe UI", 8), anchor="w").pack(fill="x")
    ttk.Entry(cell, textvariable=variable, width=width).pack(fill="x", pady=(3, 0))
    return cell


def button_row(parent: tk.Misc) -> tk.Frame:
    row = tk.Frame(parent, bg=UI["panel"])
    row.pack(fill="x", pady=(8, 0))
    return row


def text_log(parent: tk.Misc, height: int = 12) -> tk.Text:
    """Read-only log that mirrors terminal lines."""
    shell = tk.Frame(parent, bg=UI["panel"])
    shell.pack(fill="both", expand=True, pady=(8, 0))
    scroll = ttk.Scrollbar(shell, orient="vertical")
    log = tk.Text(
        shell, height=height, bg=UI["field"], fg=UI["text"], insertbackground=UI["text"],
        relief="flat", wrap="word", font=("Consolas", 9), yscrollcommand=scroll.set,
        highlightthickness=1, highlightbackground=UI["border"],
    )
    scroll.configure(command=log.yview)
    scroll.pack(side="right", fill="y")
    log.pack(side="left", fill="both", expand=True)
    log.configure(state="disabled")
    return log


def append_log(widget: tk.Text, line: str) -> None:
    widget.configure(state="normal")
    widget.insert("end", line.rstrip() + "\n")
    widget.see("end")
    widget.configure(state="disabled")


def status_chip(parent: tk.Misc, title: str) -> tk.Label:
    chip = tk.Label(
        parent, text=f"{title}: —", bg=UI["sidebar"], fg=UI["muted"],
        font=FONT_BOLD, padx=10, pady=4,
    )
    return chip
