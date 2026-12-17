"""Extract the exact 2D piece artwork from the user supplied board reference."""

from pathlib import Path

import numpy as np
import cv2
from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "models" / "chess2d"
REFERENCE = ASSETS / "reference_board.png"
X0, Y0, CELL = 5, 10, 94
LIGHT = np.array((234, 237, 209), dtype=np.float32)
DARK = np.array((118, 149, 86), dtype=np.float32)

# (piece name, color, file, rank-from-top)
SOURCES = {
    "black_rook": ("rook", "black", 0, 0),
    "white_rook": ("rook", "white", 0, 7),
    "black_knight": ("knight", "black", 1, 0),
    # Use the e5 knight: the d5 square in the reference has a translucent move arrow.
    "white_knight": ("knight", "white", 4, 3),
    "black_bishop": ("bishop", "black", 3, 7),
    "white_bishop": ("bishop", "white", 5, 1),
    "black_queen": ("queen", "black", 3, 0),
    "black_king": ("king", "black", 4, 1),
    "white_king": ("king", "white", 4, 7),
    "black_pawn": ("pawn", "black", 1, 1),
    # This pawn sits on a clean square; the a2 square has the arrow overlay.
    "white_pawn": ("pawn", "white", 4, 4),
}


def extract_cell(reference: np.ndarray, file: int, row: int) -> tuple[np.ndarray, np.ndarray]:
    x, y = X0 + file * CELL, Y0 + row * CELL
    crop = reference[y:y + CELL, x:x + CELL].copy()
    if crop.shape[:2] != (CELL, CELL):
        raise RuntimeError(f"Reference crop at file={file}, row={row} is out of bounds")
    # Use the exact flat board color, rather than estimating it from crop edges
    # (outer rounded corners and the screenshot's move arrow can contaminate them).
    background = LIGHT if (file + row) % 2 == 0 else DARK
    distance = np.sqrt(np.sum((crop.astype(np.float32) - background) ** 2, axis=2))
    alpha = np.clip(distance * (255.0 / 42.0), 0, 255)
    # The four outer board corners show the app's charcoal frame instead of
    # the square color. Those pixels are outside the artwork and must stay clear.
    if (file, row) == (0, 0):
        alpha[:10, :10] = 0
    elif (file, row) == (7, 0):
        alpha[:10, -10:] = 0
    elif (file, row) == (0, 7):
        alpha[-10:, :10] = 0
    elif (file, row) == (7, 7):
        alpha[-10:, -10:] = 0
    # Unmix antialiased edge pixels from the original square so sprites look
    # clean when drawn over the opposite board color.
    amount = np.maximum(alpha[..., None] / 255.0, 0.02)
    foreground = (crop.astype(np.float32) - background * (1.0 - amount)) / amount
    foreground = np.clip(foreground, 0, 255).astype(np.uint8)
    # Discard the screenshot's board/frame edges and move-arrow fragments. The
    # illustrated piece is the largest connected high-contrast shape in each cell.
    count, labels, stats, _centroids = cv2.connectedComponentsWithStats(
        (alpha >= 100).astype(np.uint8), connectivity=8
    )
    if count > 1:
        main_label = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
        main_shape = (labels == main_label).astype(np.uint8)
        keep = cv2.dilate(main_shape, np.ones((7, 7), np.uint8), iterations=1)
        alpha = np.where(keep > 0, alpha, 0)
    return foreground, alpha.astype(np.uint8)


def main() -> None:
    reference = np.asarray(Image.open(REFERENCE).convert("RGB"))
    extracted = {}
    for name, (kind, color, file, row) in SOURCES.items():
        pixels, alpha = extract_cell(reference, file, row)
        rgba = np.dstack((pixels, alpha))
        extracted[name] = Image.fromarray(rgba, mode="RGBA")
        extracted[name].save(ASSETS / f"{name}.png", optimize=True)

    # There is no white queen on the reference board. Recolor the queen's exact silhouette,
    # preserving its dark outline and edge antialiasing.
    queen = np.asarray(extracted["black_queen"]).copy()
    rgb = queen[..., :3].astype(np.float32)
    luminance = rgb.mean(axis=2)
    interior = np.array((250, 250, 245), dtype=np.float32)
    outline = np.array((39, 38, 35), dtype=np.float32)
    boundary = np.clip((luminance - 42.0) / 28.0, 0, 1)[..., None]
    queen[..., :3] = (outline * (1 - boundary) + interior * boundary).astype(np.uint8)
    Image.fromarray(queen, mode="RGBA").save(ASSETS / "white_queen.png", optimize=True)
    print(f"Wrote 12 piece sprites from {REFERENCE}")


if __name__ == "__main__":
    main()
