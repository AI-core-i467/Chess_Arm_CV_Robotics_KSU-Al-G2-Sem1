"""Play and analysis page: board, engine, and manual moves."""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from ui.occupancy_map import OccupancyMapView
from ui.theme import FONT, FONT_BOLD, UI
from ui.widgets import append_log, button_row, card, text_log


class PlayPage(tk.Frame):
    """Move log, board, and game controls."""

    def __init__(self, parent: tk.Misc, app) -> None:
        super().__init__(parent, bg=UI["bg"])
        self.app = app
        self.columnconfigure(0, weight=1)
        self.columnconfigure(1, weight=0)
        self.rowconfigure(0, weight=1)

        main_area = tk.Frame(self, bg=UI["bg"])
        main_area.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        main_area.columnconfigure(0, weight=1)
        main_area.rowconfigure(0, weight=1)

        board_card = tk.Frame(main_area, bg=UI["panel"], highlightthickness=1, highlightbackground=UI["border"])
        board_card.grid(row=0, column=0, sticky="nsew", pady=(0, 8))
        self.board_host = tk.Frame(board_card, bg=UI["panel"])
        self.board_host.pack(fill="both", expand=True, padx=8, pady=8)

        side = tk.Frame(self, bg=UI["bg"])
        side.grid(row=0, column=1, sticky="nsew")

        camera_controls = card(side, "Vision play", "Play saves the baseline; Refresh searches for one legal move.")
        camera_controls.pack(fill="x", pady=(0, 8))
        row = button_row(camera_controls)
        self.play_button = ttk.Button(row, text="Play", style="Accent.TButton", command=app.toggle_play)
        self.play_button.pack(side="left", fill="x", expand=True)
        self.camera_status = tk.Label(camera_controls, text="Camera disconnected", bg=UI["panel"], fg=UI["muted"], anchor="w")
        self.camera_status.pack(fill="x", pady=(6, 0))

        panel = card(side, "ESP32 camera bridge", "LCD and buttons share the camera bridge USB connection.")
        panel.pack(fill="x", pady=(0, 8))
        self.panel_status = tk.Label(panel, text="Shares the camera bridge USB connection", bg=UI["panel"], fg=UI["muted"], anchor="w")
        self.panel_status.pack(fill="x", pady=(6, 0))

        game = card(side, "Game", "White moves on the board. Stockfish replies as Black.")
        game.pack(fill="x", pady=(0, 8))
        self.message = tk.Label(
            game, text="You play White. Click a piece, or type a move.",
            bg=UI["panel"], fg=UI["text"], font=FONT, anchor="w", justify="left", wraplength=420,
        )
        self.message.pack(fill="x")
        self.eval_var = tk.StringVar(value="Evaluation: —")
        tk.Label(game, textvariable=self.eval_var, bg=UI["panel"], fg=UI["gold"], font=FONT_BOLD, anchor="w").pack(fill="x", pady=(6, 0))
        self.arm_execution = tk.Label(
            game, text="Stockfish → arm: ON (always enabled)",
            bg=UI["teal_dim"], fg=UI["teal"], font=FONT_BOLD, anchor="w", padx=8, pady=7,
        )
        self.arm_execution.pack(fill="x", pady=(8, 0))
        tk.Label(
            game, text="Requires the arm connection and motors to be active.",
            bg=UI["panel"], fg=UI["muted"], anchor="w", justify="left", wraplength=420,
        ).pack(fill="x", pady=(4, 0))

        occupancy = card(side, "Occupancy 8×8", "Green: match · red: different · amber: uncertain.")
        occupancy.pack(fill="x", pady=(0, 8))
        self.occupancy_map = OccupancyMapView(occupancy)
        self.occupancy_map.pack(fill="x")

        settings = card(side, "Engine")
        settings.pack(fill="x", pady=(0, 8))
        row = tk.Frame(settings, bg=UI["panel"])
        row.pack(fill="x")
        tk.Label(row, text="Skill", bg=UI["panel"], fg=UI["muted"]).pack(side="left")
        self.skill = tk.Spinbox(
            row, from_=0, to=20, width=5, textvariable=app.skill_var,
            bg=UI["field"], fg=UI["text"], buttonbackground=UI["panel_hi"], relief="flat",
        )
        self.skill.pack(side="left", padx=(6, 16))
        tk.Label(row, text="Think ms", bg=UI["panel"], fg=UI["muted"]).pack(side="left")
        self.think = tk.Spinbox(
            row, from_=100, to=10000, increment=100, width=7, textvariable=app.think_var,
            bg=UI["field"], fg=UI["text"], buttonbackground=UI["panel_hi"], relief="flat",
        )
        self.think.pack(side="left", padx=(6, 0))
        self.engine_label = tk.Label(settings, text="Stockfish: checking…", bg=UI["panel"], fg=UI["muted"], anchor="w")
        self.engine_label.pack(fill="x", pady=(8, 0))

        actions = button_row(settings)
        ttk.Button(actions, text="New game", command=app.new_game).pack(side="left", fill="x", expand=True, padx=(0, 4))
        ttk.Button(actions, text="Undo", command=app.undo_turn).pack(side="left", fill="x", expand=True, padx=4)
        ttk.Button(actions, text="Flip board", command=app.flip_board).pack(side="left", fill="x", expand=True, padx=(4, 0))
        actions = button_row(settings)
        ttk.Button(actions, text="Resync camera", command=app.request_resync).pack(side="left", fill="x", expand=True)

        moves = card(side, "Moves")
        moves.pack(fill="both", expand=True)
        self.move_log = text_log(moves, height=8)
    def set_message(self, text: str) -> None:
        self.message.configure(text=text)

    def set_engine(self, text: str, ok: bool) -> None:
        self.engine_label.configure(text=text, fg=UI["success"] if ok else UI["gold"])

    def set_evaluation(self, text: str) -> None:
        self.eval_var.set(f"Evaluation: {text}")

    def set_moves(self, lines: list[str]) -> None:
        self.move_log.configure(state="normal")
        self.move_log.delete("1.0", "end")
        self.move_log.configure(state="disabled")
        for line in lines:
            append_log(self.move_log, line)

    def add_terminal(self, line: str) -> None:
        self.app.terminal_write("Game", line)

    def set_camera_status(self, text: str) -> None:
        self.camera_status.configure(text=text)
        self.app.refresh_panel_display(text)

    def set_panel_status(self, text: str, connected: bool) -> None:
        self.panel_status.configure(text=text, fg=UI["success"] if connected else UI["muted"])

    def set_play_label(self, text: str, *, enabled: bool = True) -> None:
        self.play_button.configure(text=text, state="normal" if enabled else "disabled")

