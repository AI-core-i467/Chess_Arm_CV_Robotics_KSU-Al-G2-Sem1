"""Board outline, perspective warp, and square-name mapping.

The camera image is oriented first (mirror, flip, rotate). After the wooden
board is found, it is warped to a square so each of the 64 cells can be scored
on its own. Square names follow the saved a1 corner and file axis.
"""

from __future__ import annotations

import cv2
import numpy as np

BOARD_CORNER_OPTIONS = ("أسفل يمين", "أسفل يسار", "أعلى يسار", "أعلى يمين")
FILES_AXIS_OPTIONS = ("أفقي", "رأسي")
DEFAULT_BOARD_ORIENTATION = "a1 أسفل يمين · a→h رأسي"
WARP_SIZE = 512


def orientation_text(a1_corner: str, files_axis: str) -> str:
    """Build the orientation string used by square naming."""
    return f"a1 {a1_corner} · a→h {files_axis}"


def orient_camera_frame(
    frame: np.ndarray,
    *,
    mirror: bool = True,
    flip: bool = False,
    rotate_ccw: int = 90,
) -> np.ndarray:
    """Apply the saved camera transform.

    The historical default mirrors horizontally and rotates 90 degrees
    counter-clockwise, which matches the ESP32-CAM mount used with this project.
    """
    image = frame
    if mirror:
        image = cv2.flip(image, 1)
    if flip:
        image = cv2.flip(image, 0)
    turns = (int(rotate_ccw) // 90) % 4
    rotations = {
        1: cv2.ROTATE_90_COUNTERCLOCKWISE,
        2: cv2.ROTATE_180,
        3: cv2.ROTATE_90_CLOCKWISE,
    }
    if turns:
        image = cv2.rotate(image, rotations[turns])
    return image


def square_name_from_image_cell(row: int, col: int, orientation: str) -> str:
    """Map an image row/column to chess notation for the saved board rotation."""
    a1_at_top = "أعلى" in orientation
    a1_at_left = "يسار" in orientation
    files_are_vertical = "رأسي" in orientation
    if files_are_vertical:
        file_index = row if a1_at_top else 7 - row
        rank = col + 1 if a1_at_left else 8 - col
    else:
        file_index = col if a1_at_left else 7 - col
        rank = row + 1 if a1_at_top else 8 - row
    return f"{chr(ord('a') + file_index)}{rank}"


def order_corners(points: np.ndarray) -> np.ndarray:
    """Return quadrilateral vertices as top-left, top-right, bottom-right, bottom-left."""
    points = np.asarray(points, dtype=np.float32).reshape(4, 2)
    center = points.mean(axis=0)
    angles = np.arctan2(points[:, 1] - center[1], points[:, 0] - center[0])
    ordered = points[np.argsort(angles)]
    top_left = int(np.argmin(ordered.sum(axis=1)))
    return np.roll(ordered, -top_left, axis=0).astype(np.float32)


def inset_corners(corners: np.ndarray, fraction: float = 0.98) -> np.ndarray:
    """Pull the playing-field corners slightly inside the wooden frame."""
    center = np.asarray(corners, dtype=np.float32).reshape(4, 2).mean(axis=0)
    corners = np.asarray(corners, dtype=np.float32).reshape(4, 2)
    return center + (corners - center) * fraction


def _checker_pattern_stats(frame: np.ndarray, corners: np.ndarray) -> tuple[float, float]:
    """Return tile-lightness contrast and checker agreement for a candidate."""
    inner = inset_corners(corners, 0.98)
    stats_size = 256
    rectified = cv2.warpPerspective(
        frame,
        cv2.getPerspectiveTransform(
            inner.astype(np.float32),
            np.asarray([[0, 0], [stats_size - 1, 0], [stats_size - 1, stats_size - 1], [0, stats_size - 1]], dtype=np.float32),
        ),
        (stats_size, stats_size),
    )
    gray = cv2.cvtColor(rectified, cv2.COLOR_BGR2GRAY)
    cell = stats_size // 8
    margin = cell * 3 // 10
    tile_levels = np.asarray([
        np.median(gray[row * cell + margin:(row + 1) * cell - margin,
                        col * cell + margin:(col + 1) * cell - margin])
        for row in range(8) for col in range(8)
    ]).reshape(8, 8)
    even_mean = float(np.mean(np.concatenate((tile_levels[::2, ::2].ravel(), tile_levels[1::2, 1::2].ravel()))))
    odd_mean = float(np.mean(np.concatenate((tile_levels[::2, 1::2].ravel(), tile_levels[1::2, ::2].ravel()))))
    contrast = abs(even_mean - odd_mean)
    expected_bright = np.fromfunction(lambda row, col: (row + col) % 2 == 0, (8, 8), dtype=int)
    if even_mean < odd_mean:
        expected_bright = ~expected_bright
    agreement = float(np.mean((tile_levels > (even_mean + odd_mean) / 2) == expected_bright))
    return contrast, agreement


def _corner_score(frame: np.ndarray, corners: np.ndarray) -> float:
    contrast, agreement = _checker_pattern_stats(frame, corners)
    if not np.isfinite(contrast) or not np.isfinite(agreement):
        return -1.0
    return contrast * agreement


def _valid_quad(corners: np.ndarray, width: int, height: int) -> bool:
    points = order_corners(corners)
    if not np.isfinite(points).all():
        return False
    if np.any(points[:, 0] < 0) or np.any(points[:, 0] >= width):
        return False
    if np.any(points[:, 1] < 0) or np.any(points[:, 1] >= height):
        return False
    contour = np.rint(points).astype(np.int32).reshape(-1, 1, 2)
    return bool(cv2.isContourConvex(contour) and cv2.contourArea(contour) > width * height * 0.08)


def _refine_board_corners(frame: np.ndarray, corners: np.ndarray) -> np.ndarray:
    """Refine contour corners against the board's full 8×8 checker pattern."""
    height, width = frame.shape[:2]
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    seed = order_corners(corners).reshape(4, 1, 2).astype(np.float32)
    criteria = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_MAX_ITER, 40, 0.01)
    try:
        found = cv2.cornerSubPix(gray, seed.copy(), (5, 5), (-1, -1), criteria)
    except cv2.error:
        found = seed
    choices = [
        order_corners(seed.reshape(4, 2)),
        order_corners(found.reshape(4, 2)),
    ]
    choices = [choice for choice in choices if _valid_quad(choice, width, height)]
    if not choices:
        return order_corners(seed.reshape(4, 2))
    best = max(choices, key=lambda item: _corner_score(frame, item))
    best = best.copy()

    # Contour corners often land on the wooden frame. Search a small local
    # neighborhood and keep only shifts that improve checker alignment.
    radius = max(2, int(min(width, height) * 0.012))
    step = max(1, radius // 2)
    offsets = range(-radius, radius + 1, step)
    for _ in range(2):
        changed = False
        for index in range(4):
            corner_best = best.copy()
            corner_score = _corner_score(frame, best)
            for dx in offsets:
                for dy in offsets:
                    candidate = best.copy()
                    candidate[index] += (dx, dy)
                    candidate = order_corners(candidate)
                    if not _valid_quad(candidate, width, height):
                        continue
                    score = _corner_score(frame, candidate)
                    if score > corner_score + 0.01:
                        corner_best, corner_score = candidate, score
            if not np.array_equal(corner_best, best):
                best = corner_best
                changed = True
        if not changed:
            break

    return order_corners(best)


def _mask_quadrilaterals(mask: np.ndarray, width: int, height: int) -> list[np.ndarray]:
    """Turn a segmentation or edge mask into plausible board quadrilaterals."""
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    min_area, max_area = width * height * 0.12, width * height * 0.98
    candidates: list[np.ndarray] = []
    for contour in sorted(contours, key=cv2.contourArea, reverse=True)[:20]:
        area = cv2.contourArea(contour)
        if not min_area <= area <= max_area:
            continue
        hull = cv2.convexHull(contour)
        perimeter = cv2.arcLength(hull, True)
        polygons = []
        for epsilon in (0.01, 0.015, 0.02, 0.03, 0.04):
            polygon = cv2.approxPolyDP(hull, epsilon * perimeter, True)
            if len(polygon) == 4:
                polygons.append(order_corners(polygon))
        if polygons:
            candidates.extend(polygons)
        else:
            candidates.append(order_corners(cv2.boxPoints(cv2.minAreaRect(hull))))
    return candidates


def _checkerboard_outer_quad(frame: np.ndarray) -> np.ndarray | None:
    """Estimate outer board corners by extrapolating the detected inner 7×7 grid."""
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    finder = getattr(cv2, "findChessboardCornersSB", None)
    if finder is None:
        return None
    flags = (
        getattr(cv2, "CALIB_CB_NORMALIZE_IMAGE", 0)
        | getattr(cv2, "CALIB_CB_EXHAUSTIVE", 0)
    )
    try:
        found, points = finder(gray, (7, 7), flags=flags)
    except cv2.error:
        return None
    if not found or points is None or len(points) != 49:
        return None
    grid = np.asarray(points, dtype=np.float32).reshape(7, 7, 2)
    tl = grid[0, 0] - 0.5 * (grid[0, 1] - grid[0, 0]) - 0.5 * (grid[1, 0] - grid[0, 0])
    tr = grid[0, 6] + 0.5 * (grid[0, 6] - grid[0, 5]) - 0.5 * (grid[1, 6] - grid[0, 6])
    br = grid[6, 6] + 0.5 * (grid[6, 6] - grid[6, 5]) + 0.5 * (grid[6, 6] - grid[5, 6])
    bl = grid[6, 0] - 0.5 * (grid[6, 1] - grid[6, 0]) + 0.5 * (grid[6, 0] - grid[5, 0])
    return order_corners(np.asarray([tl, tr, br, bl], dtype=np.float32))


def _score_board_candidate(frame: np.ndarray, corners: np.ndarray) -> float | None:
    """Score one candidate by geometry and the rectified 8×8 tile pattern."""
    height, width = frame.shape[:2]
    corners = order_corners(corners)
    if not _valid_quad(corners, width, height):
        return None
    top = np.linalg.norm(corners[1] - corners[0])
    bottom = np.linalg.norm(corners[2] - corners[3])
    left = np.linalg.norm(corners[3] - corners[0])
    right = np.linalg.norm(corners[2] - corners[1])
    aspect = ((top + bottom) / 2) / max(1.0, (left + right) / 2)
    if not 0.68 <= aspect <= 1.45:
        return None
    contrast, agreement = _checker_pattern_stats(frame, corners)
    if contrast < 16 or agreement < 0.72:
        return None
    return contrast * agreement


def _corner_distance(first: np.ndarray, second: np.ndarray) -> float:
    """Mean corresponding-corner distance for already ordered quads."""
    return float(np.mean(np.linalg.norm(order_corners(first) - order_corners(second), axis=1)))


def detect_board(frame: np.ndarray) -> np.ndarray | None:
    """Fuse five board-edge methods, then refine the strongest consensus."""
    height, width = frame.shape[:2]
    if height < 80 or width < 80:
        return None
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    lab = cv2.cvtColor(frame, cv2.COLOR_BGR2LAB)
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    kernel_size = max(3, min(11, (min(height, width) // 90) | 1))
    close_kernel = np.ones((kernel_size, kernel_size), np.uint8)

    # Five independent proposal methods. The checker pattern is still used to
    # validate every quadrilateral, so warm objects nearby do not win by color.
    warm_hsv = cv2.inRange(hsv, np.array([5, 30, 50], np.uint8), np.array([42, 255, 245], np.uint8))
    lab_warm = ((lab[:, :, 2] > 136) & (lab[:, :, 0] > 45)) | ((lab[:, :, 2] > 150) & (lab[:, :, 1] > 108))
    edges = cv2.Canny(cv2.GaussianBlur(gray, (5, 5), 0), 45, 130)
    adaptive = cv2.adaptiveThreshold(
        gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 31, 4,
    )
    methods = [
        _mask_quadrilaterals(cv2.morphologyEx(warm_hsv, cv2.MORPH_CLOSE, close_kernel), width, height),
        _mask_quadrilaterals(cv2.morphologyEx(lab_warm.astype(np.uint8) * 255, cv2.MORPH_CLOSE, close_kernel), width, height),
        _mask_quadrilaterals(cv2.morphologyEx(edges, cv2.MORPH_CLOSE, close_kernel), width, height),
        _mask_quadrilaterals(cv2.morphologyEx(adaptive, cv2.MORPH_CLOSE, close_kernel), width, height),
    ]
    checker_quad = _checkerboard_outer_quad(frame)
    methods.append([checker_quad] if checker_quad is not None else [])

    # Each method contributes at most one independently scored result.
    results: list[tuple[float, np.ndarray]] = []
    for candidates in methods:
        best_method: tuple[float, np.ndarray] | None = None
        seen: list[np.ndarray] = []
        for candidate in candidates:
            candidate = order_corners(candidate)
            if any(_corner_distance(candidate, previous) < 1.5 for previous in seen):
                continue
            seen.append(candidate)
            score = _score_board_candidate(frame, candidate)
            if score is not None and (best_method is None or score > best_method[0]):
                best_method = score, candidate
        if best_method is not None:
            results.append(best_method)

    if not results:
        return None

    # Choose the medoid with the most nearby methods; discard outliers before
    # averaging so a bad color/edge proposal cannot pull the board off-center.
    tolerance = max(5.0, min(height, width) * 0.02)
    neighbor_counts = [
        sum(_corner_distance(candidate, other) <= tolerance for _, other in results)
        for _, candidate in results
    ]
    medoid_index = max(range(len(results)), key=lambda index: (neighbor_counts[index], results[index][0]))
    medoid_score, medoid = results[medoid_index]
    cluster = [
        (score, candidate) for score, candidate in results
        if _corner_distance(candidate, medoid) <= tolerance
    ]

    if len(cluster) >= 2:
        weights = np.asarray([max(score, 1.0) for score, _ in cluster], dtype=np.float32)
        weights /= float(weights.sum())
        consensus = sum(weight * order_corners(candidate) for weight, (_, candidate) in zip(weights, cluster))
        refined = _refine_board_corners(frame, consensus)
        consensus_score = _score_board_candidate(frame, refined)
        if consensus_score is not None and consensus_score >= medoid_score * 0.90:
            return refined

    # If methods disagree, use the strongest medoid (closest multi-method result).
    return _refine_board_corners(frame, medoid)


def warp_board(frame: np.ndarray, corners: np.ndarray, size: int = WARP_SIZE) -> np.ndarray:
    """Perspective-warp the playing field to a square image."""
    inner = inset_corners(corners)
    destination = np.asarray([[0, 0], [size - 1, 0], [size - 1, size - 1], [0, size - 1]], dtype=np.float32)
    transform = cv2.getPerspectiveTransform(inner.astype(np.float32), destination)
    return cv2.warpPerspective(frame, transform, (size, size), flags=cv2.INTER_LINEAR)


def draw_board_overlay(
    frame: np.ndarray,
    corners: np.ndarray | None,
    *,
    show_grid: bool = True,
    pointer: tuple[int, int] | None = None,
) -> np.ndarray:
    """Draw the detected outline and an 8x8 grid on a copy of the frame."""
    image = frame.copy()
    if corners is not None:
        outer = np.rint(corners).astype(np.int32).reshape((-1, 1, 2))
        cv2.polylines(image, [outer], True, (80, 220, 170), 2, cv2.LINE_AA)
        inner = inset_corners(corners)
        cv2.polylines(
            image, [np.rint(inner).astype(np.int32).reshape((-1, 1, 2))],
            True, (0, 210, 255), 1, cv2.LINE_AA,
        )
        if show_grid:
            board = np.asarray([[0, 0], [8, 0], [8, 8], [0, 8]], dtype=np.float32)
            transform = cv2.getPerspectiveTransform(board, inner.astype(np.float32))
            for division in range(1, 8):
                for line in (
                    np.asarray([[[division, 0]], [[division, 8]]], dtype=np.float32),
                    np.asarray([[[0, division]], [[8, division]]], dtype=np.float32),
                ):
                    points = np.rint(cv2.perspectiveTransform(line, transform)).astype(np.int32).reshape((-1, 2))
                    cv2.line(image, tuple(points[0]), tuple(points[1]), (255, 190, 0), 1, cv2.LINE_AA)
    if pointer is not None:
        cv2.circle(image, pointer, 5, (255, 0, 255), 2, cv2.LINE_AA)
    return image
