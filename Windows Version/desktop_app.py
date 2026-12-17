"""Launch Chess Arm.

The window is built in ``ui.main_window``. This file stays the entry point
used by ``run.bat``.
"""

from __future__ import annotations

import sys
import tempfile
import traceback
from pathlib import Path


def main() -> None:
    log_path = Path(__file__).resolve().parent / "logs" / "chess-arm-crash.log"
    try:
        import tkinter as tk

        from ui.main_window import ChessArmApp

        root = tk.Tk()
        def report_callback_exception(exc_type, exc_value, exc_traceback):
            detail = "".join(traceback.format_exception(exc_type, exc_value, exc_traceback))
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                with log_path.open("a", encoding="utf-8") as handle:
                    handle.write("\n[Tk callback exception]\n")
                    handle.write(detail)
            except OSError:
                print(detail, file=sys.stderr)
        root.report_callback_exception = report_callback_exception
        ChessArmApp(root)
        root.mainloop()
    except Exception:
        original_traceback = traceback.format_exc()
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(original_traceback)
        except OSError as log_error:
            fallback = Path(tempfile.gettempdir()) / "chess-arm-crash.log"
            try:
                with fallback.open("a", encoding="utf-8") as handle:
                    handle.write(original_traceback)
                print(f"Crash log saved to {fallback}; {log_path} was unavailable: {log_error}", file=sys.stderr)
            except OSError as fallback_error:
                print(f"Could not write crash logs ({log_error}; fallback: {fallback_error}).", file=sys.stderr)
                print(original_traceback, file=sys.stderr)
        raise


if __name__ == "__main__":
    main()
