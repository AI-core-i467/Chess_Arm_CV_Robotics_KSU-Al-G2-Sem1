"""Frame-difference move detector.

Approach (based on Chess CAM Vision):
  1. ``set_baseline(warped)``  — save the current board image as reference.
  2. ``detect(warped)`` — compare a new warped frame against the baseline and
     return observed source/destination coordinates. The game controller owns
     legality and explicitly commits a new baseline after the turn completes.

Change detection:
  • Convert both frames to LAB.
  • Subtract the board-wide median delta (compensates for global exposure /
    white-balance drift between frames).
  • For each of the 64 squares compute the fraction of center pixels whose
    per-pixel change magnitude exceeds PIXEL_CHANGE_MIN.
  • Apply an adaptive threshold (median + k·MAD) to nominate changed squares.
  • Confirm each nomination with a meaningful occupancy transition or a
    piece-side change before reporting it as a real board change.

Move direction:
  • Use the source and destination transitions; special moves may change
    three or four squares.
  • Save the two checkerboard floor colors from interior square samples and
    use square parity to identify the expected floor color. Compare piece
    pixels against that color to tell dark pieces from light pieces. This
    also detects a capture, where the destination piece changes side.
  • Use piece-colour analysis to determine which square was vacated (source)
    and which was filled (destination).
  • Fall back to board-density comparison when piece colour is ambiguous
    (e.g. a captured piece leaves a bare tile that gains background colour).
  • Report the inferred (source, destination) pair without consulting the
    current chess position.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import cv2
import numpy as np

from vision.board_geometry import (
    WARP_SIZE,
    order_corners,
    square_name_from_image_cell,
    warp_board,
)

# ── tuneable constants ────────────────────────────────────────────────────────

# Per-pixel change magnitude threshold (in LAB units).
PIXEL_CHANGE_MIN: float = 32.0
PIXEL_CHANGE_MIN_DARK: float = 22.0

# Adaptive threshold: changed_score > median + K_MAD * MAD  → square changed.
K_MAD: float = 3.0
# Hard floor for the adaptive threshold (ignores very quiet boards).
THRESHOLD_FLOOR: float = 0.16
DARK_THRESHOLD_FLOOR: float = 0.08

# HSV brightness cutoffs for piece-colour detection.
DARK_VALUE_MAX: int = 90
DARK_SAT_MAX: int = 110
BRIGHT_VALUE_MIN: int = 210
BRIGHT_SAT_MAX: int = 110
MIN_TILE_FOCUS: float = 4.0  # lower-percentile score; empty wooden squares have little texture
PIECE_RATIO_MIN: float = 0.10    # minimum foreground fraction in the broad center patch
PIECE_SIDE_RATIO_MIN: float = 0.18  # minimum dark/light share of foreground pixels

# Background-density: fraction of interior pixels matching the saved checker colors.
BG_DIST_MAX: float = 24.0        # LAB distance for light squares
DARK_BG_DIST_MAX: float = 34.0   # wider tolerance for textured dark squares
BG_GAIN_MIN: float = 0.06        # gain in bg-density to call a square emptied
MIN_OCCUPANCY_DELTA: float = 0.08  # minimum background-density shift for a real move
DARK_SQUARE_OCCUPANCY_DELTA: float = 0.08  # keep all square-change thresholds at an 8% minimum
PIECE_BG_DIST_MIN: float = 18.0   # LAB distance from the saved tile color to count as foreground
WHITE_PIECE_MIN_PRESENCE: float = 0.14  # preserve small but real white pieces on light tiles
MIN_PIECE_PRESENCE: float = 0.08
WHITE_COMPONENT_MIN_FRACTION: float = 0.08  # ignore small bright wood patches on empty squares
LOCAL_FLOOR_BLEND: float = 0.15  # limit per-square wood-grain bias; rely mostly on calibrated tile colors
MAX_SOURCE_REMAINDER: float = 0.40
MIN_DESTINATION_PRESENCE_RATIO: float = 0.40
# Translation drift (pixels in the warped board image) tolerated between the
# baseline and a new frame before the frame is treated as a real board shift.
MAX_FRAME_DRIFT_PX: float = 4.0

# ── logging ───────────────────────────────────────────────────────────────────

_listeners: list = []


def subscribe_vision_log(listener) -> None:
    _listeners.append(listener)


def vision_log(message: str) -> None:
    line = message if message.startswith("[VISION]") else f"[VISION] {message}"
    print(line, flush=True)
    for cb in list(_listeners):
        try:
            cb(line)
        except Exception:
            continue


# ── data class ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class VisionMove:
    """A coordinate-only proposal produced by Vision, with no game rules."""

    source: str
    destination: str

    @property
    def command(self) -> str:
        return f"{self.source}-->{self.destination}"

    def uci(self) -> str:
        """Return concatenated coordinates for compatibility with old callers."""
        return f"{self.source}{self.destination}"


@dataclass
class VisionDecision:
    kind: str                               # "move" | "unchanged" | "ambiguous" | "rejected" | ...
    move: VisionMove | None = None
    confidence: float = 0.0
    second: float = 0.0
    squares: list[str] = field(default_factory=list)
    reason: str = ""
    occupancy: list[float] = field(default_factory=list)
    message: str = ""


# ── low-level helpers ─────────────────────────────────────────────────────────

def _changed_cells(
    before: np.ndarray,
    after: np.ndarray,
    square_colors: tuple[np.ndarray, np.ndarray] | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Return (scores 8×8, changed_mask 8×8 bool).

    Scores are the fraction of center pixels in each square whose LAB change
    magnitude exceeds PIXEL_CHANGE_MIN after removing the global median shift.
    The adaptive threshold is  max(THRESHOLD_FLOOR, median + K_MAD * MAD).
    """
    old_lab = _lab_of(before)
    new_lab = _lab_of(after)
    delta = new_lab - old_lab
    # Remove board-wide exposure / WB shift.
    delta -= np.median(delta.reshape(-1, 3), axis=0)
    cell = before.shape[0] // 8
    margin = max(6, cell // 10)
    magnitude = np.linalg.norm(delta, axis=2)
    scores = np.zeros((8, 8), dtype=np.float32)
    for r in range(8):
        for c in range(8):
            patch = magnitude[r*cell + margin:(r+1)*cell - margin,
                              c*cell + margin:(c+1)*cell - margin]
            pixel_min = PIXEL_CHANGE_MIN
            if square_colors is not None and float(square_colors[(r + c) % 2][0]) < 180.0:
                pixel_min = PIXEL_CHANGE_MIN_DARK
            scores[r, c] = float(np.mean(patch > pixel_min))

    median = float(np.median(scores))
    mad    = float(np.median(np.abs(scores - median)))
    adaptive = median + K_MAD * mad
    changed = np.zeros((8, 8), dtype=bool)
    for row in range(8):
        for col in range(8):
            floor_threshold = THRESHOLD_FLOOR
            if square_colors is not None and float(square_colors[(row + col) % 2][0]) < 180.0:
                floor_threshold = DARK_THRESHOLD_FLOOR
            changed[row, col] = scores[row, col] > max(floor_threshold, adaptive)
    return scores, changed


def _estimate_square_colors_lab(board_img: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Estimate the two checkerboard floor colors from square interiors.

    Samples are grouped by checker parity, away from grid lines. A component
    median rejects pieces and highlights because the bare board color is the
    dominant appearance in each parity group.
    """
    lab = _lab_of(board_img)
    height, width = lab.shape[:2]
    cell_h, cell_w = height // 8, width // 8
    patch_h = max(4, int(cell_h * 0.14))
    patch_w = max(4, int(cell_w * 0.14))
    colors: list[np.ndarray] = []
    for parity in (0, 1):
        samples = []
        for row in range(8):
            for col in range(8):
                if (row + col) % 2 != parity:
                    continue
                # Sample four off-center interior regions. This avoids both
                # grid lines and the piece body that can bias central samples.
                for fy, fx in ((0.28, 0.28), (0.28, 0.72), (0.72, 0.28), (0.72, 0.72)):
                    cy = row * cell_h + int(cell_h * fy)
                    cx = col * cell_w + int(cell_w * fx)
                    y0 = max(row * cell_h + 2, cy - patch_h // 2)
                    x0 = max(col * cell_w + 2, cx - patch_w // 2)
                    y1 = min((row + 1) * cell_h - 2, y0 + patch_h)
                    x1 = min((col + 1) * cell_w - 2, x0 + patch_w)
                    patch = lab[y0:y1, x0:x1]
                    if patch.size:
                        samples.append(np.median(patch.reshape(-1, 3), axis=0))
        if not samples:
            raise ValueError("Could not sample checkerboard floor colors")
        samples_array = np.asarray(samples, dtype=np.float32)
        center = np.median(samples_array, axis=0)
        distances = np.linalg.norm(samples_array - center, axis=1)
        floor_samples = samples_array[distances <= max(18.0, float(np.percentile(distances, 70)))]
        if floor_samples.size:
            center = np.median(floor_samples, axis=0)
        colors.append(center.astype(np.float32))
    return colors[0], colors[1]


def _floor_tolerance(floor_color: np.ndarray) -> float:
    """Allow more natural wood texture variation on the darker tile class."""
    return DARK_BG_DIST_MAX if float(floor_color[0]) < 180.0 else BG_DIST_MAX


# Full-board LAB conversions are cached per image object: the same baseline
# frame is analysed by several detectors in one verification pass, and doing
# the conversion once instead of once per square cuts most of the ARM time.
_LAB_CACHE_MAX = 6
_LAB_CACHE: list[tuple[np.ndarray, np.ndarray]] = []


def _lab_of(image: np.ndarray) -> np.ndarray:
    for cached_image, cached_lab in _LAB_CACHE:
        if cached_image is image:
            return cached_lab
    lab = cv2.cvtColor(image, cv2.COLOR_BGR2LAB).astype(np.float32)
    _LAB_CACHE.append((image, lab))
    while len(_LAB_CACHE) > _LAB_CACHE_MAX:
        _LAB_CACHE.pop(0)
    return lab


def _occupancy_delta_limit(square_colors: tuple[np.ndarray, np.ndarray], row: int, col: int) -> float:
    """Use a lower transition threshold on dark tiles with lower contrast."""
    floor = square_colors[(row + col) % 2]
    return DARK_SQUARE_OCCUPANCY_DELTA if float(floor[0]) < 180.0 else MIN_OCCUPANCY_DELTA


def _local_square_floor(tile_lab: np.ndarray, parity_floor: np.ndarray) -> np.ndarray:
    """Blend each tile's own corner color with its calibrated parity color."""
    height, width = tile_lab.shape[:2]
    patch_h = max(3, int(height * 0.08))
    patch_w = max(3, int(width * 0.08))
    samples = []
    for fy, fx in ((0.10, 0.10), (0.10, 0.90), (0.90, 0.10), (0.90, 0.90)):
        cy, cx = int(height * fy), int(width * fx)
        y0 = max(0, min(height - patch_h, cy - patch_h // 2))
        x0 = max(0, min(width - patch_w, cx - patch_w // 2))
        samples.append(np.median(tile_lab[y0:y0 + patch_h, x0:x0 + patch_w].reshape(-1, 3), axis=0))
    local_floor = np.median(np.asarray(samples, dtype=np.float32), axis=0)
    return LOCAL_FLOOR_BLEND * local_floor + (1.0 - LOCAL_FLOOR_BLEND) * parity_floor


def _tile_lab(board_img: np.ndarray, row: int, col: int) -> np.ndarray:
    """Extract one square tile as its cached full-image LAB slice."""
    lab = _lab_of(board_img)
    cell = board_img.shape[0] // 8
    return lab[row*cell:(row+1)*cell, col*cell:(col+1)*cell]


def _piece_side(
    board_img: np.ndarray,
    row: int,
    col: int,
    square_colors: tuple[np.ndarray, np.ndarray] | None = None,
) -> str | None:
    """Classify a piece against its saved checkerboard floor color."""
    cell = board_img.shape[0] // 8
    y0, x0 = row * cell, col * cell
    tile = board_img[y0:y0 + cell, x0:x0 + cell]
    tile_lab = _tile_lab(board_img, row, col)
    if square_colors is None:
        square_colors = _estimate_square_colors_lab(board_img)
    floor_color = _local_square_floor(tile_lab, square_colors[(row + col) % 2])

    # Remove pixels close to the calibrated floor color so the board itself
    # is not mistaken for a piece. No square-edge samples are used.
    sample_size = min(cell, max(10, int(cell * 0.42)))
    offset = (cell - sample_size) // 2
    sample = tile[offset:offset + sample_size, offset:offset + sample_size]
    sample_lab = tile_lab[offset:offset + sample_size, offset:offset + sample_size]
    piece_distance = PIECE_BG_DIST_MIN - 3.0 if float(floor_color[0]) < 180.0 else PIECE_BG_DIST_MIN
    foreground = np.linalg.norm(sample_lab - floor_color, axis=2) > piece_distance
    foreground_count = int(np.count_nonzero(foreground))
    sample_area = sample.shape[0] * sample.shape[1]
    if foreground_count >= sample_area * 0.12:
        hsv = cv2.cvtColor(sample, cv2.COLOR_BGR2HSV)
        _, sat, val = cv2.split(hsv)
        # Brown floor texture is also dark; require near-neutral, very dark
        # pixels so it is not classified as a black piece on dark squares.
        dark_pixels = foreground & (val < DARK_VALUE_MAX) & (sat < DARK_SAT_MAX)
        light_pixels = foreground & (val > BRIGHT_VALUE_MIN) & (sat < BRIGHT_SAT_MAX)
        dark_score = float(np.count_nonzero(dark_pixels)) / foreground_count
        light_score = float(np.count_nonzero(light_pixels)) / foreground_count
        if _has_white_piece_color(
            sample_lab, floor_color,
            min_component_fraction=WHITE_COMPONENT_MIN_FRACTION,
        ):
            return "أبيض"
        if dark_score >= PIECE_SIDE_RATIO_MIN and dark_score > light_score * 1.2:
            return "أسود"

    # Keep the broader center-area classifier as a fallback for pieces whose
    # narrow center patch is mostly a gap or a shadow.
    margin = max(6, cell // 10)
    patch = tile[margin:cell - margin, margin:cell - margin]
    patch_lab = tile_lab[margin:cell - margin, margin:cell - margin]
    foreground = np.linalg.norm(patch_lab - floor_color, axis=2) > piece_distance
    foreground_count = int(np.count_nonzero(foreground))
    if foreground_count < patch.shape[0] * patch.shape[1] * PIECE_RATIO_MIN:
        return None
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
    _, sat, val = cv2.split(hsv)
    dark = float(np.count_nonzero(foreground & (val < DARK_VALUE_MAX) & (sat < DARK_SAT_MAX))) / foreground_count
    bright = float(np.count_nonzero(foreground & (val > BRIGHT_VALUE_MIN) & (sat < BRIGHT_SAT_MAX))) / foreground_count
    if _has_white_piece_color(
        patch_lab, floor_color,
        min_component_fraction=WHITE_COMPONENT_MIN_FRACTION,
    ):
        return "أبيض"
    if max(dark, bright) < PIECE_SIDE_RATIO_MIN:
        return None
    return "أسود" if dark > bright else None


def _has_white_piece_color(
    sample_lab: np.ndarray,
    floor_color: np.ndarray,
    *,
    min_component_fraction: float,
) -> bool:
    """Find a centered, connected neutral-white region distinct from wood."""
    lightness = sample_lab[:, :, 0]
    chroma = np.hypot(sample_lab[:, :, 1] - 128.0, sample_lab[:, :, 2] - 128.0)
    floor_distance = np.linalg.norm(sample_lab - floor_color, axis=2)
    # White wooden squares can be bright and nearly neutral in the camera
    # image. Require a clear lift over the *local* floor before calling a
    # centered component a white piece; the old floor-8 cutoff admitted the
    # same pale grain on every light square.
    min_lightness = max(175.0, float(floor_color[0]) + 18.0)
    candidate = (
        (lightness >= min_lightness)
        & (lightness < 254.0)
        & (chroma <= 32.0)
        & (floor_distance >= max(24.0, PIECE_BG_DIST_MIN + 6.0))
    ).astype(np.uint8)
    if not np.any(candidate):
        return False

    candidate = cv2.morphologyEx(candidate, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    count, _labels, stats, centroids = cv2.connectedComponentsWithStats(candidate, connectivity=8)
    height, width = candidate.shape
    min_area = max(12, int(candidate.size * min_component_fraction))
    for component in range(1, count):
        x, y, box_w, box_h, area = (int(value) for value in stats[component])
        center_x, center_y = centroids[component]
        if area < min_area or box_w < 3 or box_h < 3:
            continue
        if abs(center_x - width / 2) > width * 0.38 or abs(center_y - height / 2) > height * 0.38:
            continue
        aspect = box_w / max(1, box_h)
        if 0.35 <= aspect <= 2.85 and area / max(1, box_w * box_h) >= 0.20:
            return True
    return False


def _bg_density(
    board_img: np.ndarray,
    row: int,
    col: int,
    square_colors: tuple[np.ndarray, np.ndarray] | None = None,
) -> float:
    """Fraction of interior pixels matching the saved color for this parity."""
    cell = board_img.shape[0] // 8
    if square_colors is None:
        square_colors = _estimate_square_colors_lab(board_img)
    tile = board_img[row*cell:(row+1)*cell, col*cell:(col+1)*cell]
    margin = max(2, int(cell * 0.16))
    tile_lab = _tile_lab(board_img, row, col)
    center_lab = tile_lab[margin:cell-margin, margin:cell-margin]
    floor = _local_square_floor(tile_lab, square_colors[(row + col) % 2])
    dist = np.linalg.norm(center_lab - floor, axis=2)
    return float(np.mean(dist < _floor_tolerance(floor)))


def _infer_direction(before: np.ndarray, after: np.ndarray,
                     cells: list[tuple[int, int]],
                     square_colors: tuple[np.ndarray, np.ndarray]) -> tuple[tuple[int,int], tuple[int,int]] | None:
    """Find the square that became empty and the square that became occupied."""
    if len(cells) != 2:
        return None
    before_density = [_bg_density(before, *cell, square_colors) for cell in cells]
    after_density = [_bg_density(after, *cell, square_colors) for cell in cells]
    gains = [new - old for old, new in zip(before_density, after_density)]
    # Use signed density changes rather than a hard empty/occupied cutoff:
    # pieces differ in size and grid alignment, so a real move may not cross
    # one fixed density boundary in both endpoint squares.
    src_idx = [i for i, gain in enumerate(gains)
               if gain >= _occupancy_delta_limit(square_colors, *cells[i])]
    dst_idx = [i for i, gain in enumerate(gains)
               if gain <= -_occupancy_delta_limit(square_colors, *cells[i])]
    if len(src_idx) != 1 or len(dst_idx) != 1:
        return None
    return cells[src_idx[0]], cells[dst_idx[0]]


def _align_to_baseline(before: np.ndarray, after: np.ndarray) -> np.ndarray | None:
    """Undo small camera/board translation drift before comparing frames.

    Returns the aligned copy of ``after``. Returns ``None`` when the estimated
    shift exceeds ``MAX_FRAME_DRIFT_PX`` (the board really moved, so the frame
    must not be compared or committed), and the untouched ``after`` image when
    alignment cannot be estimated.
    """
    if before is None or after is None or before.shape != after.shape or before.ndim != 3:
        return after
    try:
        g1 = cv2.cvtColor(before, cv2.COLOR_BGR2GRAY)
        g2 = cv2.cvtColor(after, cv2.COLOR_BGR2GRAY)
    except cv2.error:
        return after
    if g1.shape[:2] != g2.shape[:2]:
        return after
    # Register on a downscaled copy: sub-pixel accuracy is enough for a few
    # pixels of drift, and this keeps the ECC search fast on the Raspberry Pi.
    factor = 256.0 / max(g1.shape[0], g1.shape[1])
    if factor < 1.0:
        g1 = cv2.resize(g1, None, fx=factor, fy=factor, interpolation=cv2.INTER_AREA)
        g2 = cv2.resize(g2, None, fx=factor, fy=factor, interpolation=cv2.INTER_AREA)
    else:
        factor = 1.0
    warp = np.eye(2, 3, dtype=np.float32)
    try:
        _cc, warp = cv2.findTransformECC(
            g1, g2, warp, motionType=cv2.MOTION_TRANSLATION,
            criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 30, 1e-4),
            gaussFiltSize=5,
        )
    except cv2.error:
        return after
    dx = float(warp[0, 2]) / factor
    dy = float(warp[1, 2]) / factor
    if abs(dx) > MAX_FRAME_DRIFT_PX or abs(dy) > MAX_FRAME_DRIFT_PX:
        return None
    if abs(dx) < 0.05 and abs(dy) < 0.05:
        return after
    correction = np.asarray([[1.0, 0.0, -dx], [0.0, 1.0, -dy]], dtype=np.float32)
    return cv2.warpAffine(
        after, correction, (after.shape[1], after.shape[0]),
        flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE,
    )


# ── main detector ─────────────────────────────────────────────────────────────

class OccupancyDetector:
    """Frame-difference detector; the app explicitly commits accepted baselines."""

    def __init__(self, settings: dict | None = None) -> None:
        self.settings      = dict(settings or {})
        self.orientation   = str(self.settings.get("orientation") or "a1 أسفل يمين · a→h أفقي")
        self.calibration: dict = dict(self.settings.get("calibration") or {})
        self.square_colors_lab = self._load_square_colors(self.calibration.get("square_colors_lab"))
        self.corners: np.ndarray | None = None
        self._baseline: np.ndarray | None = None   # last confirmed warped frame
        self._frames: list[np.ndarray] = []        # unused burst buffer (kept for compat)
        self._hard = np.full(64, np.nan, dtype=np.float32)
        self.last_grid = np.zeros((8, 8), dtype=np.float32)
        self.last_warped: np.ndarray | None = None
        # occupancy_grid() is pure per input image; caching the last result
        # avoids recomputing the same 64-square scan for every verification
        # helper that runs on the identical baseline/sample frame.
        self._occupancy_grid_cache: tuple[np.ndarray, np.ndarray] | None = None

    # ── settings / outline ───────────────────────────────────────────────────

    def update_settings(self, settings: dict) -> None:
        self.settings    = dict(settings)
        self.orientation = str(settings.get("orientation") or self.orientation)

    @staticmethod
    def _load_square_colors(value) -> tuple[np.ndarray, np.ndarray] | None:
        try:
            colors = np.asarray(value, dtype=np.float32)
            if colors.shape == (2, 3) and np.all(np.isfinite(colors)):
                return colors[0].copy(), colors[1].copy()
        except (TypeError, ValueError):
            pass
        return None

    def reset_outline(self) -> None:
        self.corners = None

    def set_manual_corners(self, oriented_bgr: np.ndarray, points) -> None:
        """Save the manually selected board corners in frame-relative form."""
        height, width = oriented_bgr.shape[:2]
        corners = order_corners(np.asarray(points, dtype=np.float32))
        if not np.isfinite(corners).all():
            raise ValueError("Enter finite X/Y coordinates for all four corners.")
        if np.any(corners[:, 0] < 0) or np.any(corners[:, 0] >= width) or np.any(corners[:, 1] < 0) or np.any(corners[:, 1] >= height):
            raise ValueError(f"Every corner must be inside the frame (X 0–{width - 1}, Y 0–{height - 1}).")
        contour = np.rint(corners).astype(np.int32).reshape(-1, 1, 2)
        if not cv2.isContourConvex(contour) or cv2.contourArea(contour) < width * height * 0.08:
            raise ValueError("The four points must surround the board in a convex shape.")
        self.corners = corners
        self.calibration["manual_corners"] = {
            "normalized": (corners / np.asarray([max(width - 1, 1), max(height - 1, 1)], dtype=np.float32)).tolist(),
            "frame_size": [int(width), int(height)],
        }

    def set_orientation(self, orientation: str) -> None:
        self.orientation = orientation

    @property
    def calibrated(self) -> bool:
        return self._baseline is not None

    @property
    def baseline_frame(self) -> np.ndarray | None:
        """Return a copy of the active image-comparison baseline."""
        return self._baseline.copy() if self._baseline is not None else None

    def clear_frames(self) -> None:
        self._frames.clear()

    def reset_tracking(self) -> None:
        self._frames.clear()
        self._hard[:] = np.nan

    # ── warp helpers ─────────────────────────────────────────────────────────

    def lock_outline(self, oriented_bgr: np.ndarray) -> bool:
        if self.corners is None:
            saved = self.calibration.get("manual_corners")
            try:
                normalized = np.asarray(saved["normalized"], dtype=np.float32).reshape(4, 2)
                if np.isfinite(normalized).all() and np.all((normalized >= 0) & (normalized <= 1)):
                    height, width = oriented_bgr.shape[:2]
                    self.corners = normalized * np.asarray([max(width - 1, 1), max(height - 1, 1)], dtype=np.float32)
            except (KeyError, TypeError, ValueError):
                self.corners = None
        return self.corners is not None

    def warp(self, oriented_bgr: np.ndarray) -> np.ndarray | None:
        # Lock the outline on the first clear frame and keep those corners for
        # the rest of the session so every frame uses the same square mapping.
        if not self.lock_outline(oriented_bgr):
            return None
        warped = warp_board(oriented_bgr, self.corners, WARP_SIZE)
        self.last_warped = warped
        return warped

    def confirms_occupancy_transition(
        self,
        before: np.ndarray,
        after: np.ndarray,
        expected_sides: dict[str, tuple[str | None, str | None]],
    ) -> bool:
        """Use the calibrated 8×8 color map on move squares only.

        A move is confirmed when each affected square matches its known
        before/after occupancy and piece color. Unrelated squares are ignored,
        so lighting or small image noise elsewhere cannot veto a real move.
        """
        if before is None or after is None or not expected_sides:
            return False
        after = _align_to_baseline(before, after)
        if after is None:
            return False
        side_code = {None: 0, "أبيض": 1, "أسود": 2}
        before_grid = self.occupancy_grid(before)
        after_grid = self.occupancy_grid(after)
        cells = {self._sq_name(row, col): (row, col) for row in range(8) for col in range(8)}
        checked = 0
        uncertain = 0
        black_ambiguous = 0
        for square, (old_side, new_side) in expected_sides.items():
            if old_side == new_side:
                continue
            if old_side not in side_code or new_side not in side_code:
                return False
            cell = cells.get(square.lower())
            if cell is None:
                return False
            row, col = cell
            # An uncertain cell (3/4) neither confirms nor vetoes on its own;
            # confirmed mismatches still fail immediately. Cells that should
            # hold a black piece are often reported as uncertain because the
            # dark pieces sit on dark tiles, so count them as ambiguous
            # confirmations instead of plain uncertainty.
            if before_grid[row, col] > 4 or after_grid[row, col] > 4:
                return False
            if before_grid[row, col] == 3 or before_grid[row, col] == 4:
                if old_side == "أسود" and before_grid[row, col] == 4:
                    black_ambiguous += 1
                else:
                    uncertain += 1
            elif before_grid[row, col] != side_code[old_side]:
                return False
            if after_grid[row, col] == 3 or after_grid[row, col] == 4:
                if new_side == "أسود" and after_grid[row, col] == 4:
                    black_ambiguous += 1
                else:
                    uncertain += 1
            elif after_grid[row, col] != side_code[new_side]:
                return False
            checked += 1
        return checked > 0 and (uncertain < checked or black_ambiguous >= 1)

    def confirms_move_transition(
        self,
        before: np.ndarray,
        after: np.ndarray,
        expected_sides: dict[str, tuple[str | None, str | None]],
        principal_move: tuple[str, str],
        *,
        allow_black_side_ambiguity: bool = False,
    ) -> bool:
        """Require visual occupancy/color transitions on every move square."""
        cells = {self._sq_name(row, col): (row, col) for row in range(8) for col in range(8)}
        if not expected_sides:
            return False
        after = _align_to_baseline(before, after)
        if after is None:
            return False
        for square, (old_side, new_side) in expected_sides.items():
            cell = cells.get(square.lower())
            if cell is None:
                return False
            old_density = _bg_density(before, *cell, self.square_colors_lab)
            new_density = _bg_density(after, *cell, self.square_colors_lab)
            observed_old_side = _piece_side(before, *cell, self.square_colors_lab)
            observed_new_side = _piece_side(after, *cell, self.square_colors_lab)

            if old_side is None:
                if observed_old_side is not None and not (
                    allow_black_side_ambiguity and new_side == "أسود"
                ):
                    return False
            elif (
                observed_old_side is not None
                and observed_old_side != old_side
                and not (allow_black_side_ambiguity and old_side == "أسود")
            ):
                return False

            if new_side is None:
                if observed_new_side is not None and not (
                    allow_black_side_ambiguity and old_side == "أسود"
                ):
                    return False
            elif (
                observed_new_side is not None
                and observed_new_side != new_side
                and not (allow_black_side_ambiguity and new_side == "أسود")
            ):
                return False

            if old_side is None and new_side is not None:
                if old_density - new_density < _occupancy_delta_limit(self.square_colors_lab, *cell):
                    return False
            elif old_side is not None and new_side is None:
                if new_density - old_density < _occupancy_delta_limit(self.square_colors_lab, *cell):
                    return False
            elif old_side is not None and old_side == new_side:
                # Castling also moves a rook between two occupied squares of
                # the same color; the king's source/destination checks below
                # still verify the principal move.
                continue

        source, destination = (square.lower() for square in principal_move)
        source_cell = cells.get(source)
        destination_cell = cells.get(destination)
        if source_cell is None or destination_cell is None:
            return False
        source_before = 1.0 - _bg_density(before, *source_cell, self.square_colors_lab)
        source_after = 1.0 - _bg_density(after, *source_cell, self.square_colors_lab)
        destination_after = 1.0 - _bg_density(after, *destination_cell, self.square_colors_lab)
        if source_before < MIN_PIECE_PRESENCE:
            return False
        if source_after > source_before * MAX_SOURCE_REMAINDER:
            return False
        if destination_after < max(MIN_PIECE_PRESENCE, source_before * MIN_DESTINATION_PRESENCE_RATIO):
            return False
        return True

    def compose_move_scoped_frame(
        self,
        before: np.ndarray,
        after: np.ndarray,
        squares: set[str],
    ) -> np.ndarray:
        """Copy only move-related square pixels from ``after`` onto ``before``."""
        if before is None or after is None or before.shape != after.shape or before.ndim < 2:
            raise ValueError("Move-scope frames must have matching image dimensions.")
        height, width = before.shape[:2]
        result = before.copy()
        selected = {square.lower() for square in squares}
        for row in range(8):
            y0, y1 = round(row * height / 8), round((row + 1) * height / 8)
            for col in range(8):
                if self._sq_name(row, col) not in selected:
                    continue
                x0, x1 = round(col * width / 8), round((col + 1) * width / 8)
                result[y0:y1, x0:x1] = after[y0:y1, x0:x1]
        return result

    def occupancy_grid(self, warped_bgr: np.ndarray) -> np.ndarray:
        """Return an 8×8 map: 0 empty, 1 white, 2 black, 3 occupied unknown, 4 uncertain."""
        if self._occupancy_grid_cache is not None and self._occupancy_grid_cache[0] is warped_bgr:
            return self._occupancy_grid_cache[1].copy()
        colors = self.square_colors_lab or _estimate_square_colors_lab(warped_bgr)
        grid = np.zeros((8, 8), dtype=np.uint8)
        for row in range(8):
            for col in range(8):
                presence = 1.0 - _bg_density(warped_bgr, row, col, colors)
                side = _piece_side(warped_bgr, row, col, colors)
                # Require measurable foreground before trusting a color label;
                # isolated wood grain and shadows stay empty/uncertain.
                if presence < MIN_PIECE_PRESENCE:
                    continue
                if side == "أبيض":
                    if presence >= WHITE_PIECE_MIN_PRESENCE:
                        grid[row, col] = 1
                    else:
                        grid[row, col] = 4
                    continue
                if presence >= 0.14 and side == "أسود":
                    grid[row, col] = 2
                    continue
                if side == "أسود":
                    grid[row, col] = 4
                    continue
                if presence < 0.24:
                    grid[row, col] = 4
                    continue
                if presence >= 0.34:
                    grid[row, col] = 3
                else:
                    grid[row, col] = 4
        self._occupancy_grid_cache = (warped_bgr, grid)
        return grid

    def push_warped(self, warped_bgr: np.ndarray) -> np.ndarray:
        """Store one frame (compat shim — single-frame detection, no averaging)."""
        self._frames = [warped_bgr]
        self.last_warped = warped_bgr
        return np.zeros(64, dtype=np.float32)

    def calibrate_warped(self, warped_bgr: np.ndarray, mode: str = "start") -> dict:
        """Save this frame as the baseline (replaces 'calibrate' concept)."""
        quality_ok, quality_reason = self.inspect_quality(warped_bgr, self._baseline)
        if not quality_ok:
            raise ValueError(f"Baseline rejected: {quality_reason}")
        # Refresh the checker floor colors on every accepted baseline so slow
        # lighting drift cannot reclassify bare tiles as piece foreground.
        try:
            self.square_colors_lab = _estimate_square_colors_lab(warped_bgr)
            self.calibration["square_colors_lab"] = [color.tolist() for color in self.square_colors_lab]
        except ValueError:
            if self.square_colors_lab is None:
                raise
        self._baseline = warped_bgr.copy()
        self._frames.clear()
        self._hard[:] = np.nan
        self.last_grid[:] = 0.0
        vision_log(f"Baseline saved (mode={mode})")
        return {"mode": mode}

    @staticmethod
    def inspect_quality(
        warped_bgr: np.ndarray,
        reference: np.ndarray | None = None,
    ) -> tuple[bool, str]:
        """Reject low-detail frames using absolute quality thresholds only.

        ``reference`` remains accepted for compatibility, but frame sharpness
        is no longer judged against a previously accepted baseline.
        """
        del reference
        if warped_bgr is None or warped_bgr.ndim != 3 or warped_bgr.shape[0] < 256 or warped_bgr.shape[1] < 256:
            return False, "invalid frame dimensions"
        gray = cv2.cvtColor(warped_bgr, cv2.COLOR_BGR2GRAY)
        if float(np.std(gray)) < 18.0:
            return False, "board image has too little contrast"
        sharpness, tile_focus = OccupancyDetector._focus_scores(gray)
        if sharpness < 28.0:
            return False, f"frame is blurred (sharpness {sharpness:.1f})"
        if tile_focus < MIN_TILE_FOCUS:
            return False, f"board squares lack detail (focus {tile_focus:.1f})"
        median = float(np.median(gray))
        if median < 12.0 or median > 246.0:
            return False, "frame is too dark or overexposed"
        return True, "ok"

    @staticmethod
    def _focus_scores(gray: np.ndarray) -> tuple[float, float]:
        """Measure whole-board and per-square detail, excluding grid borders."""
        global_focus = float(cv2.Laplacian(gray, cv2.CV_64F).var())
        cell = min(gray.shape[0], gray.shape[1]) // 8
        margin = max(4, cell // 7)
        tile_scores: list[float] = []
        for row in range(8):
            for col in range(8):
                y0, x0 = row * cell + margin, col * cell + margin
                tile = gray[y0:(row + 1) * cell - margin, x0:(col + 1) * cell - margin]
                if tile.size:
                    tile_scores.append(float(cv2.Laplacian(tile, cv2.CV_64F).var()))
        local_focus = float(np.percentile(tile_scores, 35)) if tile_scores else 0.0
        return global_focus, local_focus

    # ── main API ─────────────────────────────────────────────────────────────

    def decide(self, *_compatibility_args) -> VisionDecision:
        """Compare frames and return observed coordinates without game-rule checks."""
        if self._baseline is None:
            d = VisionDecision(kind="uncalibrated", reason="no baseline",
                               message="Rejected: no baseline — run Calibrate first")
            vision_log(d.message)
            return d
        if not self._frames:
            d = VisionDecision(kind="rejected", reason="no frame",
                               message="Rejected: no frame pushed")
            vision_log(d.message)
            return d

        current = self._frames[-1]
        aligned = _align_to_baseline(self._baseline, current)
        if aligned is None:
            d = VisionDecision(
                kind="rejected", reason="board shifted",
                message="Rejected: the board or camera moved too much between frames",
            )
            vision_log(d.message)
            return d
        current = aligned
        if self.square_colors_lab is None:
            self.square_colors_lab = _estimate_square_colors_lab(self._baseline)
            self.calibration["square_colors_lab"] = [color.tolist() for color in self.square_colors_lab]
        scores, raw_changed = _changed_cells(self._baseline, current, self.square_colors_lab)

        # Pixel differences only nominate cells. Keep a cell as changed only
        # when its occupancy crosses empty/occupied by a meaningful amount,
        # or a capture visibly changes the occupied piece's side.
        changed = np.zeros((8, 8), dtype=bool)
        for row, col in np.argwhere(raw_changed):
            changed[int(row), int(col)] = self._has_material_transition(
                self._baseline, current, int(row), int(col)
            )

        self.last_grid = changed.astype(np.float32)
        cells = [(int(r), int(c)) for r, c in np.argwhere(changed)]
        names = [self._sq_name(r, c) for r, c in cells]

        # ── no change ────────────────────────────────────────────────────────
        if len(cells) == 0:
            d = VisionDecision(kind="unchanged", message="Unchanged")
            return d

        # A chess move always changes at least its source and destination.
        # An isolated changed square is typically the piece rocking in place,
        # a hand/shadow edge, or camera noise; still try to pair it with its
        # strongest neighbour transition before giving up.
        if len(cells) == 1:
            pair = self._pair_single_square(cells[0], self._baseline, current, self.square_colors_lab)
            if pair is None:
                d = VisionDecision(
                    kind="unchanged",
                    reason="single-square appearance shift",
                    message="No move: appearance changed inside one square only",
                )
                return d
            cells = [pair[0], pair[1]]
            names = [self._sq_name(r, c) for r, c in cells]

        # ── too many squares changed (hand / shadow) ──────────────────────
        if len(cells) > 4:
            pair = self._find_move(cells, self._baseline, current, self.square_colors_lab)
            if pair is not None:
                cells = [pair[0], pair[1]]
                names = [self._sq_name(r, c) for r, c in cells]
            else:
                d = VisionDecision(
                    kind="rejected", reason="too many squares",
                    squares=names,
                    message=f"Rejected: {len(cells)} squares changed — hand or shadow?",
                )
                vision_log(d.message)
                return d

        # ── try to identify source and destination ────────────────────────
        source, destination = self._find_move(cells, self._baseline, current, self.square_colors_lab)

        if source is None or destination is None:
            d = VisionDecision(
                kind="ambiguous", squares=names,
                reason="direction unclear",
                message=f"Ambiguous: changed squares {', '.join(names)} — direction unclear",
            )
            return d

        src_name = self._sq_name(*source)
        dst_name = self._sq_name(*destination)

        square_names_valid = (
            len(src_name) == 2 and src_name[0] in "abcdefgh" and src_name[1] in "12345678"
            and len(dst_name) == 2 and dst_name[0] in "abcdefgh" and dst_name[1] in "12345678"
        )
        if not square_names_valid:
            d = VisionDecision(
                kind="rejected", reason="invalid square name",
                message=f"Rejected: invalid square {src_name}/{dst_name}",
            )
            vision_log(d.message)
            return d

        move = VisionMove(src_name, dst_name)
        changed_names = [src_name, dst_name]
        d = VisionDecision(
            kind="move", move=move,
            confidence=1.0, second=0.0,
            squares=changed_names,
            message=f"Visual candidate: {src_name}-->{dst_name}",
        )
        return d

    def materially_changed_squares(self, before: np.ndarray, after: np.ndarray) -> set[str]:
        """Return squares whose piece occupancy or side changed between frames."""
        colors = self.square_colors_lab or _estimate_square_colors_lab(before)
        after = _align_to_baseline(before, after)
        if after is None:
            return set()
        _scores, raw_changed = _changed_cells(before, after, colors)
        return {
            self._sq_name(int(row), int(col))
            for row, col in np.argwhere(raw_changed)
            if self._has_material_transition(before, after, int(row), int(col))
        }

    def commit_baseline(self, warped_bgr: np.ndarray) -> bool:
        """Advance only for a quality-approved frame after a completed turn."""
        try:
            self.calibrate_warped(warped_bgr, "accepted move")
        except ValueError as exc:
            vision_log(f"Rejected baseline: {exc}")
            return False
        return True

    def resync(self, *_compatibility_args) -> VisionDecision:
        """Force-accept the current frame as the new baseline without move detection."""
        if self._frames:
            frame = self._frames[-1]
            quality_ok, quality_reason = self.inspect_quality(frame, self._baseline)
            if not quality_ok:
                message = f"Resync rejected: {quality_reason}; previous baseline kept"
                vision_log(message)
                return VisionDecision(kind="rejected", reason=quality_reason, message=message)
            self.calibrate_warped(frame, "resync")
            self._frames.clear()
        msg = "Resync: baseline updated from latest frame"
        vision_log(msg)
        return VisionDecision(kind="resync", confidence=1.0, message=msg)

    # ── internals ────────────────────────────────────────────────────────────

    def _has_material_transition(
        self,
        before: np.ndarray,
        after: np.ndarray,
        row: int,
        col: int,
    ) -> bool:
        """Reject pixel motion that did not change a square's chess occupancy."""
        old_density = _bg_density(before, row, col, self.square_colors_lab)
        new_density = _bg_density(after, row, col, self.square_colors_lab)
        old_side = _piece_side(before, row, col, self.square_colors_lab)
        new_side = _piece_side(after, row, col, self.square_colors_lab)
        density_gain = new_density - old_density

        # Do not depend on crossing a fixed empty/occupied boundary: perspective
        # and piece size can leave one endpoint on the same side of that cutoff.
        threshold = _occupancy_delta_limit(self.square_colors_lab, row, col)
        if density_gain >= threshold or density_gain <= -threshold:
            return True

        # A capture can keep occupancy similar, so also accept a visible side swap.
        if old_side is not None and new_side is not None:
            return old_side != new_side

        # A capture can also show up as a piece that stays a piece while its
        # colour changes, with the captured piece never classified (typical
        # for black pieces on dark tiles). Accept it when the square was
        # measurably occupied before and carries a classified piece after,
        # or vice versa, so the destination square of a capture is kept.
        before_presence = 1.0 - old_density
        after_presence = 1.0 - new_density
        if old_side is None and new_side is not None and before_presence >= MIN_PIECE_PRESENCE:
            return True
        if old_side is not None and new_side is None and after_presence >= MIN_PIECE_PRESENCE:
            return True
        return False

    def _sq_name(self, row: int, col: int) -> str:
        return square_name_from_image_cell(row, col, self.orientation)

    def _pair_single_square(
        self,
        cell: tuple[int, int],
        before: np.ndarray,
        after: np.ndarray,
        square_colors: tuple[np.ndarray, np.ndarray],
    ) -> tuple[tuple[int, int], tuple[int, int]] | None:
        """Pair one visually changed square with its strongest transition partner.

        A quiet move can leave only one square above the pixel-change floor when
        the piece lands near the centre of an already occupied destination (a
        capture). Compare every other square's signed occupancy change and
        accept the pair only when it matches the observed transition.
        """
        row, col = cell
        old_density = _bg_density(before, row, col, square_colors)
        new_density = _bg_density(after, row, col, square_colors)
        gain = new_density - old_density
        cell_emptied = gain >= _occupancy_delta_limit(square_colors, row, col)
        cell_filled = gain <= -_occupancy_delta_limit(square_colors, row, col)
        if not cell_emptied and not cell_filled:
            return None
        best: tuple[float, tuple[int, int]] | None = None
        for other_row in range(8):
            for other_col in range(8):
                if (other_row, other_col) == cell:
                    continue
                other_old_density = _bg_density(before, other_row, other_col, square_colors)
                other_new_density = _bg_density(after, other_row, other_col, square_colors)
                other_gain = other_new_density - other_old_density
                if cell_emptied and other_gain <= -_occupancy_delta_limit(square_colors, other_row, other_col):
                    strength = abs(other_gain)
                elif cell_filled and other_gain >= _occupancy_delta_limit(square_colors, other_row, other_col):
                    strength = abs(other_gain)
                elif (
                    (cell_emptied or cell_filled)
                    and 1.0 - other_old_density >= MIN_PIECE_PRESENCE
                    and 1.0 - other_new_density >= MIN_PIECE_PRESENCE
                    and (_piece_side(before, other_row, other_col, square_colors)
                         != _piece_side(after, other_row, other_col, square_colors))
                ):
                    # A capture destination stays occupied while the piece on
                    # it changes; treat that visible side change as a partner.
                    strength = abs(other_gain) + MIN_OCCUPANCY_DELTA
                else:
                    continue
                if best is None or strength > best[0]:
                    best = (strength, (other_row, other_col))
        if best is None:
            return None
        return (cell, best[1]) if cell_emptied else (best[1], cell)

    def _find_move(
        self,
        cells: list[tuple[int, int]],
        before: np.ndarray,
        after: np.ndarray,
        square_colors: tuple[np.ndarray, np.ndarray],
    ) -> tuple[tuple[int,int] | None, tuple[int,int] | None]:
        """Return (source_cell, destination_cell) or (None, None) if unclear."""
        if len(cells) == 2:
            # First infer direction from empty/occupied transitions.
            direction = _infer_direction(before, after, cells, square_colors)
            if direction:
                return direction

            # Method 1: piece colour — one square lost its piece, the other gained one.
            before_sides = [_piece_side(before, r, c, square_colors) for r, c in cells]
            after_sides  = [_piece_side(after,  r, c, square_colors) for r, c in cells]
            removed = [cells[i] for i in range(2) if before_sides[i] and not after_sides[i]]
            added   = [cells[i] for i in range(2)
                       if after_sides[i] and (not before_sides[i] or before_sides[i] != after_sides[i])]
            if len(removed) == 1 and len(added) == 1:
                return removed[0], added[0]

        # Castling, en passant, or noisy frames produce 3+ changed squares.
        # Score every candidate (source, destination) pair from the changed
        # squares by its signed occupancy transition and keep the unique best.
        candidates: list[tuple[float, tuple[int, int], tuple[int, int]]] = []
        for source in cells:
            for destination in cells:
                if source == destination:
                    continue
                s_row, s_col = source
                d_row, d_col = destination
                source_gain = (
                    _bg_density(after, s_row, s_col, square_colors)
                    - _bg_density(before, s_row, s_col, square_colors)
                )
                dest_gain = (
                    _bg_density(after, d_row, d_col, square_colors)
                    - _bg_density(before, d_row, d_col, square_colors)
                )
                if source_gain < _occupancy_delta_limit(square_colors, s_row, s_col):
                    continue
                if dest_gain > -_occupancy_delta_limit(square_colors, d_row, d_col):
                    continue
                source_side = _piece_side(before, s_row, s_col, square_colors)
                dest_side = _piece_side(after, d_row, d_col, square_colors)
                if source_side is not None and dest_side is None:
                    continue  # a capture keeps a piece on the destination
                strength = source_gain - dest_gain
                candidates.append((strength, source, destination))
        if not candidates:
            # Capture-aware fallback: the emptied source pairs with a square
            # that stayed occupied while its piece visibly changed colour.
            for source in cells:
                s_row, s_col = source
                if (_bg_density(after, s_row, s_col, square_colors)
                        - _bg_density(before, s_row, s_col, square_colors)
                        < _occupancy_delta_limit(square_colors, s_row, s_col)):
                    continue
                for destination in cells:
                    if destination == source:
                        continue
                    d_row, d_col = destination
                    if (_piece_side(before, d_row, d_col, square_colors)
                            != _piece_side(after, d_row, d_col, square_colors)
                            and 1.0 - _bg_density(after, d_row, d_col, square_colors) >= MIN_PIECE_PRESENCE):
                        candidates.append((MIN_OCCUPANCY_DELTA, source, destination))
                        break
        if len(candidates) >= 1:
            best_strength = max(item[0] for item in candidates)
            best = [item for item in candidates if item[0] >= best_strength - 1e-6]
            if len(best) == 1:
                return best[0][1], best[0][2]
        return None, None

    def _debug(self, occupancy: np.ndarray) -> None:
        if not self.settings.get("debug_occupancy"):
            return
        lines = ["[VISION] change scores (ranks 8→1)"]
        for rank in range(7, -1, -1):
            row_vals = " ".join(
                f"{occupancy[rank * 8 + f]:.2f}" for f in range(8)
            )
            lines.append(f"[VISION] {rank+1}: {row_vals}")
        text = "\n".join(lines)
        print(text, flush=True)
        for cb in list(_listeners):
            try:
                cb(text)
            except Exception:
                continue


# ── module helpers ────────────────────────────────────────────────────────────

def _jaccard(a: set[int], b: set[int]) -> float:
    if not a and not b:
        return 1.0
    union = a | b
    return len(a & b) / len(union) if union else 1.0
