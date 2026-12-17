"""Launch the Chess Arm controller with only its shared terminal visible."""

from __future__ import annotations

import tkinter as tk

from ui.main_window import ChessArmApp


def main() -> None:
    root = tk.Tk()
    ChessArmApp(root, terminal_only=True)
    root.mainloop()


if __name__ == "__main__":
    main()
