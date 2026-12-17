from __future__ import annotations

import tkinter as tk

from ui.theme import UI


class OccupancyMapView(tk.Frame):
    """Show camera occupancy beside the expected game position."""

    def __init__(self, parent: tk.Misc) -> None:
        super().__init__(parent, bg=UI["panel"])
        self.canvas = tk.Canvas(self, width=144, height=144, bg=UI["panel"], highlightthickness=0)
        self.canvas.pack(anchor="center")
        self.status = tk.Label(
            self,
            text="Waiting for a camera frame",
            bg=UI["panel"],
            fg=UI["muted"],
            anchor="w",
            justify="left",
            wraplength=300,
        )
        self.status.pack(fill="x", pady=(4, 0))
        self._observed = None
        self._expected = None
        self.update_grids(None, None)

    def update_grids(self, observed, expected) -> None:
        self._observed = observed.copy() if observed is not None else None
        self._expected = expected.copy() if expected is not None else None
        self.canvas.delete("all")

        cell, margin = 16, 8
        for row in range(8):
            for col in range(8):
                x0, y0 = margin + col * cell, margin + row * cell
                x1, y1 = x0 + cell, y0 + cell
                tile = "#e5e8d1" if (row + col) % 2 == 0 else "#758f58"
                actual = int(self._observed[row, col]) if self._observed is not None else None
                target = int(self._expected[row, col]) if self._expected is not None else None

                outline, width = "#30352b", 1
                if target is not None and actual is not None:
                    if actual in (3, 4):
                        outline, width = "#f3aa45", 2
                    elif actual != target:
                        outline, width = "#e35d6a", 2
                    else:
                        outline, width = "#45b88d", 2
                self.canvas.create_rectangle(x0, y0, x1, y1, fill=tile, outline=outline, width=width)

                if actual is None:
                    if target in (1, 2):
                        color = "#f5f4ed" if target == 1 else "#20252b"
                        self.canvas.create_oval(
                            x0 + 4, y0 + 4, x1 - 4, y1 - 4,
                            fill="", outline=color, width=2, dash=(2, 2),
                        )
                elif actual in (1, 2, 3):
                    color = {1: "#f5f4ed", 2: "#20252b", 3: "#f3aa45"}[actual]
                    self.canvas.create_oval(
                        x0 + 3, y0 + 3, x1 - 3, y1 - 3,
                        fill=color, outline="#222821", width=1,
                    )
                elif actual == 4:
                    self.canvas.create_oval(
                        x0 + 5, y0 + 5, x1 - 5, y1 - 5,
                        fill="", outline="#f3aa45", width=2,
                    )

        if self._observed is None:
            if self._expected is None:
                self.status.configure(text="No game position or camera frame", fg=UI["muted"])
            else:
                self.status.configure(text="Game position shown; capture a frame to compare", fg=UI["muted"])
            return
        if self._expected is None:
            self.status.configure(text="Camera occupancy; no game position to compare", fg=UI["muted"])
            return

        known = self._observed <= 2
        uncertain = int((~known).sum())
        matches = int(((self._observed == self._expected) & known).sum())
        mismatches = int((known & (self._observed != self._expected)).sum())
        color = UI["success"] if mismatches == 0 and uncertain == 0 else UI["gold"]
        self.status.configure(
            text=f"Camera vs game: {matches}/64 match · {mismatches} differ · {uncertain} uncertain",
            fg=color,
        )
