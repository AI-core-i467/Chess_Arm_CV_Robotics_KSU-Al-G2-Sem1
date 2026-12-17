"""Shared dark theme for every Chess Arm page."""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk

UI = {
    "bg": "#0B1220",
    "sidebar": "#101B2D",
    "panel": "#121E30",
    "panel_hi": "#1B2A40",
    "border": "#293A52",
    "teal": "#35B8A6",
    "teal_dim": "#173E42",
    "gold": "#E6B65C",
    "text": "#E7EEF7",
    "muted": "#9AACC1",
    "field": "#0E1828",
    "success": "#56C596",
    "danger": "#E16B72",
    "on_accent": "#07131B",
}

FONT = ("Segoe UI", 10)
FONT_BOLD = ("Segoe UI", 10, "bold")
FONT_TITLE = ("Segoe UI", 16, "bold")


def apply_theme(root: tk.Misc) -> ttk.Style:
    """Apply the same colors, padding, and fonts to ttk and Tk widgets."""
    root.configure(bg=UI["bg"])
    root.option_add("*Font", FONT)
    root.option_add("*Background", UI["bg"])
    root.option_add("*Foreground", UI["text"])
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure("TFrame", background=UI["bg"])
    style.configure("TLabel", background=UI["bg"], foreground=UI["text"], font=FONT)
    style.configure(
        "TButton", padding=(12, 8), font=FONT_BOLD,
        background=UI["panel_hi"], foreground=UI["text"], borderwidth=0, focusthickness=0,
    )
    style.map(
        "TButton",
        background=[("active", UI["teal_dim"]), ("pressed", UI["teal_dim"])],
        foreground=[("disabled", "#6E7E90")],
    )
    style.configure(
        "Accent.TButton", padding=(12, 8), font=FONT_BOLD,
        background=UI["teal"], foreground=UI["on_accent"], borderwidth=0,
    )
    style.map("Accent.TButton", background=[("active", "#4CCAB8"), ("pressed", UI["teal_dim"])])
    style.configure(
        "TEntry", padding=7, fieldbackground=UI["field"], foreground=UI["text"],
        bordercolor=UI["border"], lightcolor=UI["teal"], darkcolor=UI["border"],
    )
    style.configure(
        "TCombobox", padding=6, fieldbackground=UI["field"], foreground=UI["text"],
        background=UI["panel_hi"], arrowcolor=UI["teal"], bordercolor=UI["border"],
    )
    style.map(
        "TCombobox",
        fieldbackground=[("readonly", UI["field"])],
        foreground=[("readonly", UI["text"])],
        selectbackground=[("readonly", UI["teal_dim"])],
    )
    style.configure(
        "TCheckbutton", background=UI["panel"], foreground=UI["text"], font=FONT, padding=(4, 4),
    )
    style.map("TCheckbutton", background=[("active", UI["panel"])])
    style.configure(
        "TRadiobutton", background=UI["panel"], foreground=UI["text"], font=FONT,
    )
    style.configure(
        "Vertical.TScrollbar", background=UI["panel_hi"], troughcolor=UI["field"],
        arrowcolor=UI["muted"], bordercolor=UI["panel"],
    )
    style.configure("TNotebook", background=UI["bg"], borderwidth=0)
    style.configure(
        "TNotebook.Tab", padding=(16, 8), font=FONT_BOLD,
        background=UI["panel"], foreground=UI["muted"],
    )
    style.map(
        "TNotebook.Tab",
        background=[("selected", UI["teal_dim"])],
        foreground=[("selected", UI["teal"])],
    )
    return style
