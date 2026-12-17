"""Illustrated flat chessboard matching the supplied green-and-cream reference."""

from __future__ import annotations

import math
from pathlib import Path
import tkinter as tk
from typing import Callable

import chess
from PIL import Image, ImageTk


LIGHT = "#eaedd1"
DARK = "#769556"
OUTLINE = "#292a26"


class Board2DView(tk.Frame):
    def __init__(self, parent, board: chess.Board, on_move: Callable[[chess.Move], None]):
        super().__init__(parent, bg="#2e2d28")
        self.board = board
        self.on_move = on_move
        self.selected: chess.Square | None = None
        self.white_at_bottom = True
        self.square_bounds: dict[chess.Square, tuple[float, float, float, float]] = {}
        sprite_root = Path(__file__).resolve().parent / "models" / "chess2d"
        sprite_names = {
            f"{color}_{kind}"
            for color in ("white", "black")
            for kind in ("pawn", "knight", "bishop", "rook", "queen", "king")
        }
        self.piece_sprites = {
            path.stem: Image.open(path).convert("RGBA")
            for path in sprite_root.glob("*.png")
            if path.stem in sprite_names
        }
        self._scaled_sprites: dict[tuple[str, int], ImageTk.PhotoImage] = {}
        self.canvas = tk.Canvas(self, bg="#2e2d28", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda _event: self.redraw())
        self.canvas.bind("<Button-1>", self.board_click)
        self.redraw()

    def set_board(self, board: chess.Board) -> None:
        self.board = board
        if self.selected is not None and self.board.piece_at(self.selected) is None:
            self.selected = None
        self.redraw()
        # Vision and engine moves can update the model while Tk is also
        # processing a resize or page switch. Redraw once more after geometry
        # and pending widget updates have settled.
        self.after_idle(self.redraw)

    def set_flipped(self, flipped: bool) -> None:
        """When flipped, Black sits at the bottom of the window."""
        self.white_at_bottom = not flipped
        self.redraw()

    @staticmethod
    def rounded_rectangle(canvas, x0, y0, x1, y1, radius, **kwargs):
        points = []
        for cx, cy, start in ((x1 - radius, y0 + radius, -90), (x1 - radius, y1 - radius, 0),
                              (x0 + radius, y1 - radius, 90), (x0 + radius, y0 + radius, 180)):
            for step in range(7):
                angle = math.radians(start + step * 15)
                points.extend((cx + radius * math.cos(angle), cy + radius * math.sin(angle)))
        canvas.create_polygon(points, smooth=True, splinesteps=16, **kwargs)

    def board_click(self, event) -> None:
        square = next((sq for sq, (x0, y0, x1, y1) in self.square_bounds.items()
                       if x0 <= event.x <= x1 and y0 <= event.y <= y1), None)
        if square is None:
            return
        if self.selected is None:
            piece = self.board.piece_at(square)
            if piece and piece.color == self.board.turn:
                self.selected = square
        elif square == self.selected:
            self.selected = None
        else:
            piece = self.board.piece_at(self.selected)
            promotion_rank = 7 if piece and piece.color == chess.WHITE else 0
            is_promotion = (
                piece and piece.piece_type == chess.PAWN
                and chess.square_rank(square) == promotion_rank
            )
            if is_promotion:
                # Check that at least one promotion variant is legal, then delegate
                # piece selection to the app via on_move with promotion=None so
                # desktop_app can show the dialog.
                any_legal = any(
                    chess.Move(self.selected, square, promotion=pt) in self.board.legal_moves
                    for pt in (chess.QUEEN, chess.ROOK, chess.BISHOP, chess.KNIGHT)
                )
                if any_legal:
                    from_sq = self.selected
                    self.selected = None
                    self.redraw()
                    # Forward without promotion so desktop_app shows the dialog
                    self.on_move(chess.Move(from_sq, square))
                else:
                    self.selected = None
            else:
                move = chess.Move(self.selected, square)
                if move in self.board.legal_moves:
                    self.selected = None
                    self.on_move(move)
                elif self.board.piece_at(square) and self.board.color_at(square) == self.board.turn:
                    self.selected = square
                else:
                    self.selected = None
        self.redraw()

    def _piece_photo(self, piece: chess.Piece, cell: int) -> ImageTk.PhotoImage | None:
        name = f"{'white' if piece.color else 'black'}_{chess.piece_name(piece.piece_type)}"
        sprite = self.piece_sprites.get(name)
        if sprite is None:
            return None
        key = (name, cell)
        photo = self._scaled_sprites.get(key)
        if photo is None:
            scaled = sprite.resize((cell, cell), Image.Resampling.LANCZOS)
            photo = ImageTk.PhotoImage(scaled)
            self._scaled_sprites[key] = photo
        return photo

    def draw_piece(self, square: chess.Square, piece: chess.Piece) -> None:
        x0, y0, x1, y1 = self.square_bounds[square]
        cell = max(1, round(x1 - x0))
        photo = self._piece_photo(piece, cell)
        if photo is None:
            self.canvas.create_text(
                (x0 + x1) / 2,
                (y0 + y1) / 2,
                text=piece.unicode_symbol(),
                font=("Segoe UI Symbol", max(12, int(cell * 0.68))),
                fill="#252923" if piece.color == chess.BLACK else "#faf8ed",
            )
            return
        self.canvas.create_image(x0, y0, image=photo, anchor="nw")

    def redraw(self) -> None:
        if not hasattr(self, "canvas"):
            return
        width = max(1, self.canvas.winfo_width())
        height = max(1, self.canvas.winfo_height())
        # Leave room around the board for file and rank labels.
        size = max(64, min(width - 64, height - 64))
        x0, y0 = (width - size) / 2, (height - size) / 2
        border = max(5, round(size * .0065))
        inset = border
        board_left, board_top = x0 + inset, y0 + inset
        cell = (size - inset * 2) / 8
        self.canvas.delete("all")
        self.square_bounds = {}
        self.rounded_rectangle(self.canvas, x0, y0, x0 + size, y0 + size, max(11, round(size * .022)),
                               fill=OUTLINE, outline="#1f201c", width=1)

        for rank in range(8):
            for file in range(8):
                square = chess.square(file, rank)
                # White at the bottom keeps a1 at the lower right. Flip rotates that view.
                if self.white_at_bottom:
                    screen_file, screen_rank = 7 - file, 7 - rank
                else:
                    screen_file, screen_rank = file, rank
                x1 = board_left + screen_file * cell
                y1 = board_top + screen_rank * cell
                bounds = (x1, y1, x1 + cell, y1 + cell)
                self.square_bounds[square] = bounds
                color = LIGHT if (file + rank) % 2 else DARK
                self.canvas.create_rectangle(*bounds, fill=color, outline=color)

        last_move = self.board.peek() if self.board.move_stack else None
        if last_move:
            for square in (last_move.from_square, last_move.to_square):
                self.canvas.create_rectangle(*self.square_bounds[square], fill="#b5cc70", stipple="gray50", outline="")

        targets = set()
        captures = set()
        if self.selected is not None:
            moves = [move for move in self.board.legal_moves if move.from_square == self.selected]
            targets = {move.to_square for move in moves}
            captures = {move.to_square for move in moves if self.board.is_capture(move)}
            self.canvas.create_rectangle(*self.square_bounds[self.selected], fill="#d5c46d", stipple="gray50", outline="#f7edbc", width=2)

        for square in targets:
            left, top, right, bottom = self.square_bounds[square]
            cx, cy = (left + right) / 2, (top + bottom) / 2
            radius = max(7, cell * .105)
            if square in captures:
                self.canvas.create_oval(cx - radius * 1.3, cy - radius * 1.3, cx + radius * 1.3, cy + radius * 1.3,
                                        fill="", outline="#d9664e", width=max(3, round(cell * .04)))
            else:
                self.canvas.create_oval(cx - radius, cy - radius, cx + radius, cy + radius,
                                        fill="#678d45", outline="#f4efda", width=max(2, round(cell * .025)))
                dot = radius * .28
                self.canvas.create_oval(cx - dot, cy - dot, cx + dot, cy + dot, fill="#fff4d8", outline="")

        for square, piece in self.board.piece_map().items():
            self.draw_piece(square, piece)

        for square in captures:
            left, top, right, bottom = self.square_bounds[square]
            cx, cy = (left + right) / 2, (top + bottom) / 2
            radius = cell * .41
            self.canvas.create_oval(cx - radius, cy - radius, cx + radius, cy + radius,
                                    fill="", outline="#d9664e", width=max(2, round(cell * .025)))

        label_font = ("Segoe UI", max(8, min(14, round(cell * .18))), "bold")
        for screen_file in range(8):
            file_index = 7 - screen_file if self.white_at_bottom else screen_file
            center_x = board_left + (screen_file + .5) * cell
            self.canvas.create_text(center_x, board_top + 8 * cell + max(10, (y0 + size - board_top - 8 * cell) / 2),
                                    text=chess.FILE_NAMES[file_index], fill="#d0d0c8", font=label_font)
        for screen_rank in range(8):
            rank_index = 7 - screen_rank if self.white_at_bottom else screen_rank
            center_y = board_top + (screen_rank + .5) * cell
            self.canvas.create_text(board_left + 8 * cell + max(10, (x0 + size - board_left - 8 * cell) / 2),
                                    center_y, text=str(rank_index + 1), fill="#d0d0c8", font=label_font)
