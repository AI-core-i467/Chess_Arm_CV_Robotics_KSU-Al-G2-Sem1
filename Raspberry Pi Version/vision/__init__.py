"""Camera occupancy reading for Chess Arm."""

from vision.board_geometry import (
    BOARD_CORNER_OPTIONS,
    FILES_AXIS_OPTIONS,
    detect_board,
    orient_camera_frame,
    square_name_from_image_cell,
)
from vision.detector import OccupancyDetector, VisionDecision, VisionMove, vision_log

__all__ = [
    "BOARD_CORNER_OPTIONS",
    "FILES_AXIS_OPTIONS",
    "OccupancyDetector",
    "VisionDecision",
    "VisionMove",
    "detect_board",
    "orient_camera_frame",
    "square_name_from_image_cell",
    "vision_log",
]
