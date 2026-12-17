"""Chess move planning and serial control for the ESP32/PCA9685 arm."""

from __future__ import annotations

import json
import math
import queue
import threading
import time
from pathlib import Path

import chess
from arm_protocol import (
    ARM_AXIS_COUNT, ARM_AXIS_NAMES, ARM_AXIS_ORDER_ID, ARM_BAUD, ARM_FIRMWARE_VERSION, ARM_HOME_ANGLES, ArmProtocolError,
    format_cfg_command, format_pose_command, format_set_channel_command,
    validate_axis_map, validate_ready_line,
)
from game_panel_link import GamePanelArm

try:
    import serial
    from serial.tools import list_ports
except ImportError:  # The chess GUI can still run in simulation without pyserial.
    serial = None
    list_ports = None


APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config" / "arm.json"
BAUD = ARM_BAUD
AXIS_DEFAULTS = [
    {"channel": 0, "us0": 600, "us180": 2400, "lo": 0.0, "hi": 180.0, "home": ARM_HOME_ANGLES[0],
     "inv": 0, "vmax": 90.0, "acc": 240.0, "zero": 85.0, "direction": 1},
    {"channel": 1, "us0": 600, "us180": 2400, "lo": 0.0, "hi": 180.0, "home": ARM_HOME_ANGLES[1],
     "inv": 0, "vmax": 60.0, "acc": 150.0, "zero": 0.0, "direction": 1},
    {"channel": 2, "us0": 600, "us180": 2400, "lo": 0.0, "hi": 180.0, "home": ARM_HOME_ANGLES[2],
     "inv": 0, "vmax": 70.0, "acc": 180.0, "zero": 40.0, "direction": -1},
    {"channel": 3, "us0": 600, "us180": 2400, "lo": 0.0, "hi": 180.0, "home": ARM_HOME_ANGLES[3],
     "inv": 0, "vmax": 120.0, "acc": 300.0, "zero": 90.0, "direction": 1},
    {"channel": 4, "us0": 600, "us180": 2400, "lo": 0.0, "hi": 180.0, "home": ARM_HOME_ANGLES[4],
     "inv": 0, "vmax": 120.0, "acc": 300.0, "zero": 90.0, "direction": 1},
    {"channel": 5, "us0": 600, "us180": 2400, "lo": 0.0, "hi": 180.0, "home": ARM_HOME_ANGLES[5],
     "inv": 0, "vmax": 120.0, "acc": 300.0, "zero": 90.0, "direction": 1},
]

DEFAULT_CONFIG = {
    "enabled": False,
    "calibration_confirmed": False,
    "axis_order": ARM_AXIS_ORDER_ID,
    "port": "",
    "baud": BAUD,
    # Initial measurements supplied for this arm. The base frame is the
    # rotation-axis height (58 mm above the floor), with X/Y at that axis.
    "board_origin_x_mm": 229.0,  # rank-8 center line is 75 mm from base axis
    "board_origin_y_mm": 70.0,
    "board_yaw_deg": 90.0,
    "board_file_direction": -1,
    "board_diagonal_mm": None,
    "square_mm": 22.0,
    "piece_height_ratio_pct": 80.0,
    # Floor elevations: board=15 mm, base rotation axis=58 mm, shoulder=100 mm.
    "board_surface_z_mm": -43.0,
    "base_axis_height_mm": 58.0,
    "base_height_mm": 42.0,
    "upper_arm_mm": 119.0,
    # Effective elbow-to-wrist-tilt length: 90 mm + 35 mm wrist-axis offset.
    "forearm_mm": 125.0,
    "tool_length_mm": 125.0,
    "grip_height_mm": 8.0,
    "approach_height_mm": 30.0,
    "cartesian_step_mm": 30.0,
    "wrist_rotate_deg": 90.0,
    "gripper_open_deg": 115.0,
    "gripper_closed_deg": 88.0,
    "move_ms": 1400,
    "move_speed_dps": 50.0,
    "elbow_branch": -1,
    "capture_side": "east",
    "capture_pose": [145.0, 50.0, 115.0, 90.0, 0.0],
    "square_poses": {},
    "square_pose_estimates": {},
    "square_pose_history": {},
    "axes": AXIS_DEFAULTS,
}


def _merge_config(stored):
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if isinstance(stored, dict):
        for key, value in stored.items():
            if key != "axes" and key in cfg:
                cfg[key] = value
        if isinstance(stored.get("axes"), list):
            for index, values in enumerate(stored["axes"][:6]):
                if isinstance(values, dict):
                    cfg["axes"][index].update(values)
        if isinstance(stored.get("axes"), list) and stored.get("axis_order") != ARM_AXIS_ORDER_ID:
            # Previous Python builds ordered wrist pitch before wrist rotation.
            # The supplied firmware and physical PCA wiring use the reverse order.
            cfg["axes"][3], cfg["axes"][4] = cfg["axes"][4], cfg["axes"][3]
            for index, axis in enumerate(cfg["axes"]):
                axis["channel"] = index
            cfg["axis_order"] = ARM_AXIS_ORDER_ID
            cfg["calibration_confirmed"] = False
            cfg["enabled"] = False
    # The measured outside-corner diagonal sets the scale of the 8x8 board.
    # Older configs without a diagonal keep their stored square size.
    try:
        diagonal = float(cfg.get("board_diagonal_mm"))
        if math.isfinite(diagonal) and diagonal > 0:
            cfg["square_mm"] = diagonal / (8.0 * math.sqrt(2.0))
    except (TypeError, ValueError):
        pass
    try:
        ratio_pct = float(cfg.get("piece_height_ratio_pct"))
        if math.isfinite(ratio_pct) and ratio_pct > 0 and cfg.get("square_mm"):
            # Lift the grasp point slightly above the previous estimate so the
            # jaws close around the piece above the board surface.
            cfg["grip_height_mm"] = float(cfg["square_mm"]) * ratio_pct / 100.0 * 0.5
    except (TypeError, ValueError):
        pass
    # The physical harness is wired CH0..CH5 in the confirmed joint order.
    # Never let a stale/custom mapping silently redirect motor commands.
    for index, axis in enumerate(cfg["axes"]):
        axis["channel"] = index
    return cfg


def estimate_square_poses(config, max_distance=3.1):
    """Locally fit missing square poses from manually calibrated neighbors.

    Estimates stay separate from manual poses and are limited to squares near
    measured points so distant board locations are not guessed from sparse data.
    """
    manual = config.get("square_poses", {})
    axes = config.get("axes", [])
    if not isinstance(manual, dict) or len(axes) != ARM_AXIS_COUNT:
        return {}

    samples = []
    exact_squares = set()
    manual_values = {}
    for name, pose in manual.items():
        if not isinstance(name, str) or len(name) != 2:
            continue
        try:
            square = chess.parse_square(name.lower())
            values = [float(value) for value in pose]
        except (TypeError, ValueError):
            continue
        if len(values) != ARM_AXIS_COUNT or any(
            not math.isfinite(value)
            or not float(axis["lo"]) <= value <= float(axis["hi"])
            for value, axis in zip(values, axes)
        ):
            continue
        exact_squares.add(chess.square_name(square))
        manual_values[chess.square_name(square)] = values
        samples.append((chess.square_file(square), chess.square_rank(square), values))

    if len(samples) < 3:
        return {}

    def solve_plane(neighbors, file_index, rank_index, channel):
        matrix = [[0.0] * 3 for _ in range(3)]
        vector = [0.0] * 3
        weighted_sum = total_weight = 0.0
        for sample_file, sample_rank, pose in neighbors:
            dx, dy = sample_file - file_index, sample_rank - rank_index
            weight = 1.0 / (dx * dx + dy * dy + 0.35)
            features = (1.0, dx, dy)
            value = pose[channel]
            weighted_sum += weight * value
            total_weight += weight
            for row in range(3):
                vector[row] += weight * features[row] * value
                for column in range(3):
                    matrix[row][column] += weight * features[row] * features[column]

        augmented = [matrix[row][:] + [vector[row]] for row in range(3)]
        for column in range(3):
            pivot = max(range(column, 3), key=lambda row: abs(augmented[row][column]))
            if abs(augmented[pivot][column]) < 1e-8:
                return weighted_sum / max(total_weight, 1e-8)
            augmented[column], augmented[pivot] = augmented[pivot], augmented[column]
            divisor = augmented[column][column]
            augmented[column] = [value / divisor for value in augmented[column]]
            for row in range(3):
                if row == column:
                    continue
                factor = augmented[row][column]
                augmented[row] = [augmented[row][i] - factor * augmented[column][i]
                                  for i in range(4)]
        return augmented[0][3]

    estimates = {}
    # When d7 and d8 are both measured, use their pose difference as the
    # rank-step correction for the rest of rank 8. Fit rank 7 across files,
    # then apply that measured rank delta. This addresses a shifted top rank.
    d7_pose, d8_pose = manual_values.get("d7"), manual_values.get("d8")
    rank7_samples = [(file_index, pose) for file_index, rank_index, pose in samples
                     if rank_index == 6]
    if d7_pose is not None and d8_pose is not None and len(rank7_samples) >= 2:
        rank_delta = [top - bottom for top, bottom in zip(d8_pose, d7_pose)]

        def interpolate_rank7(file_index, channel):
            nearest = sorted(rank7_samples, key=lambda item: abs(item[0] - file_index))[:4]
            weights = [1.0 / ((sample_file - file_index) ** 2 + 0.35)
                       for sample_file, _pose in nearest]
            offsets = [sample_file - file_index for sample_file, _pose in nearest]
            values = [pose[channel] for _sample_file, pose in nearest]
            sw = sum(weights)
            sx = sum(w * dx for w, dx in zip(weights, offsets))
            sxx = sum(w * dx * dx for w, dx in zip(weights, offsets))
            sy = sum(w * value for w, value in zip(weights, values))
            sxy = sum(w * dx * value for w, dx, value in zip(weights, offsets, values))
            denominator = sw * sxx - sx * sx
            if abs(denominator) < 1e-8:
                return sy / max(sw, 1e-8)
            slope = (sw * sxy - sx * sy) / denominator
            intercept = (sy - slope * sx) / sw
            return intercept

        for file_index in range(8):
            name = f"{chr(ord('a') + file_index)}8"
            if name in exact_squares:
                continue
            pose = []
            for channel, axis in enumerate(axes):
                value = interpolate_rank7(file_index, channel) + rank_delta[channel]
                pose.append(round(max(float(axis["lo"]), min(float(axis["hi"]), value)), 2))
            estimates[name] = pose

    for square in chess.SQUARES:
        name = chess.square_name(square)
        if name in exact_squares or name in estimates:
            continue
        file_index, rank_index = chess.square_file(square), chess.square_rank(square)
        nearest = sorted(samples, key=lambda item:
                         (item[0] - file_index) ** 2 + (item[1] - rank_index) ** 2)
        if math.sqrt((nearest[0][0] - file_index) ** 2
                     + (nearest[0][1] - rank_index) ** 2) > max_distance:
            continue
        neighbors = nearest[:min(8, len(nearest))]
        pose = []
        for channel, axis in enumerate(axes):
            value = solve_plane(neighbors, file_index, rank_index, channel)
            pose.append(round(max(float(axis["lo"]),
                                  min(float(axis["hi"]), value)), 2))
        estimates[name] = pose
    return estimates


def load_arm_config():
    try:
        return _merge_config(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return _merge_config({})


def save_arm_config(config):
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    comment = None
    try:
        existing = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(existing, dict):
            comment = existing.get("_comment")
    except (OSError, ValueError, TypeError):
        comment = None
    payload = _merge_config(config)
    if comment is not None:
        payload = {"_comment": comment, **payload}
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(CONFIG_PATH)


def serial_ports():
    if list_ports is None:
        return []
    return [port.device for port in list_ports.comports()]


class ArmPlanningError(ValueError):
    pass


def compute_workspace_coverage(config: dict) -> dict:
    """Check IK reachability for all 64 squares and return a coverage report.

    Returns a dict with keys:
        reachable_count   – how many squares pass IK at grip and approach levels
        unreachable       – list of square names that fail
        max_radial_mm     – maximum horizontal reach required
        arm_max_reach_mm  – upper + forearm
        origin_suggestion – recommended board_origin that centres the board in
                            the arm's usable workspace
    """
    cfg = _merge_config(config)
    upper   = cfg.get("upper_arm_mm") or 0.0
    forearm = cfg.get("forearm_mm")   or 0.0
    approach_h = cfg.get("approach_height_mm") or 0.0
    sq      = cfg.get("square_mm") or 0.0
    ox      = cfg.get("board_origin_x_mm") or 0.0
    oy      = cfg.get("board_origin_y_mm") or 0.0

    if upper <= 0 or forearm <= 0 or sq <= 0:
        return {"reachable_count": 0, "unreachable": [], "max_radial_mm": 0,
                "arm_max_reach_mm": 0, "origin_suggestion": None,
                "error": "أبعاد الذراع أو الخانة غير مكتملة."}

    max_reach = upper + forearm
    unreachable = []
    reachable = []
    reasons = {}
    max_radial = 0.0
    planner = ArmPlanner(cfg)
    grip_points = (
        (float(cfg.get("gripper_open_deg", 115.0)), 0.0),
        (float(cfg.get("gripper_open_deg", 115.0)), approach_h),
        (float(cfg.get("gripper_closed_deg", 88.0)), 0.0),
        (float(cfg.get("gripper_closed_deg", 88.0)), approach_h),
    )
    for rank in range(8):
        for file in range(8):
            square_name = chess.square_name(chess.square(file, rank))
            try:
                point = planner._board_point(chess.square(file, rank))
                radial = math.hypot(point[0], point[1])
                max_radial = max(max_radial, radial)
                for grip, clearance in grip_points:
                    planner._pose(point, grip, clearance)
                reachable.append(square_name)
            except ArmPlanningError as exc:
                unreachable.append(square_name)
                reasons[square_name] = str(exc).splitlines()[0]

    # Suggest an origin that places the board centre at ~65% of max_reach.
    # Board centre is at (3.5*sq, 3.5*sq) relative to a1.
    # We want the board diagonal to fit: max square radial = sqrt((3.5*sq)^2 + (3.5*sq)^2).
    # Place the whole board so the furthest corner is at 0.9 * max_reach.
    half_diagonal = 3.5 * sq * math.sqrt(2.0)
    # Bring a1 close enough that h8 is within reach.
    # Minimum origin so that origin + half_diagonal + corner_offset <= 0.9 * max_reach:
    target_centre_radial = max_reach * 0.65
    # Board centre is at (ox + 3.5*sq, oy + 3.5*sq) in absolute coords.
    # For yaw=0, suggest ox=oy so that centre is on the 45° diagonal.
    suggested_half = (target_centre_radial / math.sqrt(2.0)) - 3.5 * sq
    suggested_half = max(5.0, round(suggested_half, 0))
    suggestion = {"board_origin_x_mm": suggested_half,
                  "board_origin_y_mm": suggested_half}

    return {
        "reachable_count": len(reachable),
        "reachable": reachable,
        "unreachable": unreachable,
        "unreachable_reasons": reasons,
        "max_radial_mm": max_radial,
        "arm_max_reach_mm": max_reach,
        "origin_suggestion": suggestion,
    }


class ArmPlanner:
    """Plan vertical pick-and-place movements using calibrated planar 2-link IK."""

    def __init__(self, config):
        self.cfg = _merge_config(config)

    def _number(self, key, label):
        value = self.cfg.get(key)
        try:
            result = float(value)
        except (TypeError, ValueError):
            raise ArmPlanningError(f"أدخل {label} في إعدادات الذراع.") from None
        if not math.isfinite(result):
            raise ArmPlanningError(f"قيمة {label} غير صالحة.")
        return result

    def validate(self):
        if not self.cfg.get("calibration_confirmed"):
            raise ArmPlanningError("أكمل معايرة حدود المحاور واتجاهاتها ثم علّم تأكيد المعايرة في الإعدادات.")
        ratio = self._number("piece_height_ratio_pct", "نسبة ارتفاع القطعة")
        if ratio < 1.0 or ratio > 200.0:
            raise ArmPlanningError("نسبة ارتفاع القطعة يجب أن تكون بين 1% و200% من ضلع الخانة.")
        if self._number("square_mm", "عرض خانة الشطرنج") <= 0:
            raise ArmPlanningError("عرض الخانة يجب أن يكون أكبر من صفر.")
        for key, label in (
            ("board_origin_x_mm", "إحداثي X لمركز خانة a1"),
            ("board_origin_y_mm", "إحداثي Y لمركز خانة a1"),
            ("square_mm", "مقاس الخانة بالملليمتر"),
            ("board_surface_z_mm", "ارتفاع سطح الرقعة عن قاعدة الذراع"),
            ("base_height_mm", "ارتفاع مفصل الكتف"),
            ("upper_arm_mm", "طول الذراع العلوي"),
            ("forearm_mm", "طول الساعد"),
            ("tool_length_mm", "طول الرسغ والقبضة حتى نقطة اللمس"),
            ("grip_height_mm", "ارتفاع القبض على القطعة عن سطح الرقعة"),
            ("approach_height_mm", "ارتفاع الاقتراب الآمن"),
            ("cartesian_step_mm", "خطوة تقسيم المسار"),
        ):
            if self._number(key, label) <= 0 and key not in ("board_origin_x_mm", "board_origin_y_mm", "board_surface_z_mm"):
                raise ArmPlanningError(f"يجب أن تكون قيمة {label} أكبر من صفر.")
            if key in ("board_origin_x_mm", "board_origin_y_mm", "board_surface_z_mm"):
                self._number(key, label)

        # Do not reject a move because other board squares are unreachable.
        # Each requested pose and every route waypoint is checked by _angles().
    def _board_point(self, square):
        file_direction = int(self.cfg.get("board_file_direction", 1))
        if file_direction not in (-1, 1):
            raise ArmPlanningError("اتجاه الملفات يجب أن يكون +1 أو -1.")
        local_x = (chess.square_file(square) * self._number("square_mm", "مقاس الخانة")
                   * file_direction)
        local_y = chess.square_rank(square) * self._number("square_mm", "مقاس الخانة")
        return self._board_xy(local_x, local_y)

    def _board_xy(self, local_x, local_y):
        yaw = math.radians(float(self.cfg.get("board_yaw_deg", 0.0)))
        return (
            self._number("board_origin_x_mm", "إحداثي X لمركز خانة a1") + local_x * math.cos(yaw) - local_y * math.sin(yaw),
            self._number("board_origin_y_mm", "إحداثي Y لمركز خانة a1") + local_x * math.sin(yaw) + local_y * math.cos(yaw),
            self._number("board_surface_z_mm", "ارتفاع سطح الرقعة"),
        )

    def capture_point(self, index):
        """Return the single fixed parking point centered alongside the board."""
        pose = self.capture_pose()
        if pose is not None:
            return self.forward_kinematics(pose)
        square = self._number("square_mm", "مقاس الخانة")
        side = str(self.cfg.get("capture_side", "east")).lower()
        if side == "east":
            local_x, local_y = 8.5 * square, 3.5 * square
        elif side == "west":
            local_x, local_y = -0.5 * square, 3.5 * square
        elif side == "north":
            local_x, local_y = 3.5 * square, 8.5 * square
        elif side == "south":
            local_x, local_y = 3.5 * square, -0.5 * square
        else:
            raise ArmPlanningError("اختر جانبًا صالحًا لمنطقة تجميع القطع.")
        return self._board_xy(local_x, local_y)

    def capture_pose(self):
        """Return the configured captured-piece pose, with the gripper open."""
        raw_pose = self.cfg.get("capture_pose")
        if not isinstance(raw_pose, (list, tuple)) or len(raw_pose) not in (5, 6):
            return None
        try:
            pose = [float(value) for value in raw_pose[:5]]
        except (TypeError, ValueError):
            raise ArmPlanningError("وضعية تجميع القطع يجب أن تحتوي زوايا CH0 إلى CH4 صحيحة.") from None
        if any(not math.isfinite(value) for value in pose):
            raise ArmPlanningError("زوايا وضعية تجميع القطع يجب أن تكون أرقامًا محدودة.")
        for channel, value in enumerate(pose):
            axis = self.cfg["axes"][channel]
            if not float(axis["lo"]) <= value <= float(axis["hi"]):
                raise ArmPlanningError(
                    f"زاوية وضع تجميع القطع CH{channel}={value:g}° خارج حدود المحور."
                )
        return pose + [float(self.cfg["gripper_open_deg"])]

    def _angles(self, x, y, tip_z, gripper_angle):
        base_height = self._number("base_height_mm", "ارتفاع مفصل الكتف")
        upper = self._number("upper_arm_mm", "طول الذراع العلوي")
        forearm = self._number("forearm_mm", "طول الساعد")
        tool = self._number("tool_length_mm", "طول الرسغ والقبضة")

        # Radial distance from base axis to target in the horizontal plane.
        radial = math.hypot(x, y)

        # The IK works in the vertical plane that contains (radial, Z).
        # Z is measured upward from the arm's shoulder pivot.
        # tip_z is the absolute Z of the gripper tip (positive = above base).
        min_reach = abs(upper - forearm)
        max_reach = upper + forearm
        # Search the gripper pitch independently at each Cartesian waypoint.
        # A vertical-down grasp is preferred when feasible, but can tilt to find
        # another valid wrist pose and extend the usable workspace.
        preferred_branch = 1 if int(self.cfg.get("elbow_branch", -1)) >= 0 else -1
        yaw = math.degrees(math.atan2(y, x))
        valid = []
        for branch in (preferred_branch, -preferred_branch):
            for pitch_deg in range(-180, 181):
                pitch = math.radians(pitch_deg)
                # Wrist pivot = target tip minus tool vector, in the radial/Z plane.
                wrist_r = radial - tool * math.cos(pitch)
                target_z = tip_z - tool * math.sin(pitch) - base_height
                wrist_dist = math.hypot(wrist_r, target_z)
                if wrist_dist > max_reach + 1e-3 or wrist_dist < min_reach - 1e-3:
                    continue

                cosine = (wrist_r * wrist_r + target_z * target_z
                          - upper * upper - forearm * forearm) / (2.0 * upper * forearm)
                cosine = max(-1.0, min(1.0, cosine))
                q2 = math.atan2(branch * math.sqrt(max(0.0, 1.0 - cosine * cosine)), cosine)
                q1 = (math.atan2(target_z, wrist_r)
                      - math.atan2(forearm * math.sin(q2),
                                   upper + forearm * math.cos(q2)))
                q3 = pitch - q1 - q2
                geometric = [yaw, math.degrees(q1), math.degrees(q2),
                             float(self.cfg.get("wrist_rotate_deg", 90.0)),
                             math.degrees(q3), float(gripper_angle)]

                result = []
                margins = []
                for index, (geo_val, axis) in enumerate(zip(geometric, self.cfg["axes"])):
                    zero = float(axis.get("zero", axis.get("home", 90.0)))
                    direction = -1 if int(axis.get("direction", 1)) < 0 else 1
                    offset = float(axis.get("offset", 0.0))
                    if index == 3:
                        angle = float(self.cfg.get("wrist_rotate_deg", zero))
                    elif index == 5:
                        angle = float(gripper_angle)
                    else:
                        angle = zero + direction * (geo_val + offset)
                    lo, hi = float(axis["lo"]), float(axis["hi"])
                    if angle < lo - 1e-6 or angle > hi + 1e-6:
                        result = []
                        break
                    result.append(max(lo, min(hi, angle)))
                    margins.append(min(angle - lo, hi - angle))
                if result:
                    # Prefer vertical-down, then the configured elbow branch,
                    # then the pose with more room before servo limits.
                    distance = abs(((pitch_deg + 90 + 180) % 360) - 180)
                    branch_penalty = 0 if branch == preferred_branch else 1
                    valid.append((distance, branch_penalty, -min(margins), result))

        if not valid:
            raise ArmPlanningError(
                f"النقطة ({x:.0f}, {y:.0f}) Z={tip_z:.0f} مم خارج مدى الذراع "
                "أو لا توجد زاوية قابض تحقق حدود المفاصل."
            )
        valid.sort(key=lambda item: (item[0], item[1], item[2]))
        return valid[0][3]

    def _pose(self, point, grip, clearance=0.0):
        x, y, surface_z = point
        tip_z = surface_z + self._number("grip_height_mm", "ارتفاع القبض") + clearance
        return self._angles(x, y, tip_z, grip)

    def _route_above(self, source, destination, grip, clearance, duration):
        lift = self._number("grip_height_mm", "ارتفاع القبض") + clearance
        start = (source[0], source[1], source[2] + lift)
        end = (destination[0], destination[1], destination[2] + lift)
        distance = math.dist(start, end)
        step = self._number("cartesian_step_mm", "مسافة تقسيم المسار")
        if step <= 0:
            raise ArmPlanningError("مسافة تقسيم المسار يجب أن تكون أكبر من صفر.")
        count = max(1, math.ceil(distance / step))
        route = []
        for index in range(1, count + 1):
            fraction = index / count
            x = start[0] + (end[0] - start[0]) * fraction
            y = start[1] + (end[1] - start[1]) * fraction
            z = start[2] + (end[2] - start[2]) * fraction
            route.append((self._angles(x, y, z, grip), min(duration, 800)))
        return route

    def workspace_summary(self) -> str:
        report = compute_workspace_coverage(self.cfg)
        if report.get("error"):
            return f"تحقق من المعايرة: {report['error']}"
        n = report["reachable_count"]
        u = report["unreachable"]
        arm_reach = report["arm_max_reach_mm"]
        max_r = report["max_radial_mm"]
        lines = [f"مدى الذراع: {arm_reach:.0f} مم · أقصى مسافة أفقية مطلوبة: {max_r:.0f} مم"]
        if u:
            lines.append(f"خانات في مدى الذراع: {n}/64 · خارج المدى: {', '.join(u)}")
        else:
            lines.append("جميع الخانات الـ 64 في مدى الذراع ✓")
        return "\n".join(lines)

    def forward_kinematics(self, servo_angles: list[float]) -> tuple[float, float, float]:
        """Compute gripper tip position from servo angles (for display/validation).

        Returns (x, y, z) in mm in the arm's base frame.
        Only uses CH0–CH2 and CH4 (base yaw, shoulder, elbow, wrist tilt).
        CH3 (wrist rotation) and CH5 (gripper) do not affect tip position.
        """
        axes = self.cfg["axes"]
        base_h  = self._number("base_height_mm", "ارتفاع مفصل الكتف")
        upper   = self._number("upper_arm_mm",   "طول الذراع العلوي")
        forearm = self._number("forearm_mm",      "طول الساعد")
        tool    = self._number("tool_length_mm",  "طول الرسغ والقبضة")

        def servo_to_geo(index: int, servo: float) -> float:
            axis      = axes[index]
            zero      = float(axis.get("zero",      axis.get("home", 90.0)))
            direction = -1 if int(axis.get("direction", 1)) < 0 else 1
            offset    = float(axis.get("offset", 0.0))
            # Inverse of: servo = zero + direction*(geo + offset)
            return (servo - zero) / direction - offset

        yaw_deg = servo_to_geo(0, servo_angles[0])  # base yaw
        q1_deg  = servo_to_geo(1, servo_angles[1])  # shoulder pitch
        q2_deg  = servo_to_geo(2, servo_angles[2])  # elbow pitch
        q3_deg  = servo_to_geo(4, servo_angles[4])  # wrist tilt

        yaw = math.radians(yaw_deg)
        q1  = math.radians(q1_deg)
        q2  = math.radians(q2_deg)
        q3  = math.radians(q3_deg)

        # 2-D forward kinematics in the sagittal plane:
        # Wrist pivot: (radial, z_shoulder)
        # z_shoulder starts at base_h above the floor reference.
        radial = (upper * math.cos(q1)
                  + forearm * math.cos(q1 + q2))
        z_shoulder_frame = (upper * math.sin(q1)
                            + forearm * math.sin(q1 + q2))
        # Tool tip: extend tool_length along (q1+q2+q3) direction
        q_tool = q1 + q2 + q3
        radial_tip = radial + tool * math.cos(q_tool)
        z_tip_abs  = base_h + z_shoulder_frame + tool * math.sin(q_tool)

        x = radial_tip * math.cos(yaw)
        y = radial_tip * math.sin(yaw)
        z = z_tip_abs
        return (x, y, z)

    def _pick_place(self, source, destination, duration,
                    source_pose=None, destination_pose=None):
        clearance = self._number("approach_height_mm", "ارتفاع الاقتراب")
        opened = float(self.cfg["gripper_open_deg"])
        closed = float(self.cfg["gripper_closed_deg"])
        source_open_pose = self._pose_with_gripper(source_pose, opened)
        source_closed_pose = self._pose_with_gripper(source_pose, closed)
        destination_closed_pose = self._pose_with_gripper(destination_pose, closed)
        destination_open_pose = self._pose_with_gripper(destination_pose, opened)
        source_contact = source_closed_pose or self._pose(source, closed)
        source_lift = self._pose(source, closed, clearance)
        source_arm_first = list(source_contact)
        for channel in (1, 2):  # shoulder and elbow rise while CH4 holds its angle
            source_arm_first[channel] = source_lift[channel]

        destination_approach = self._pose(destination, closed, clearance)
        destination_contact = destination_closed_pose or self._pose(destination, closed)
        destination_wrist_first = list(destination_approach)
        destination_wrist_first[4] = destination_contact[4]
        steps = [
            (self._pose(source, opened, clearance), duration),
            (source_open_pose or self._pose(source, opened), duration),
            (source_contact, 450),
            (source_arm_first, duration),
            (source_lift, duration),
        ]
        steps.extend(self._route_above(source, destination, closed, clearance, duration))
        steps.extend([
            (destination_wrist_first, duration),
            (destination_contact, duration),
            (destination_open_pose or self._pose(destination, opened), 450),
            (self._pose(destination, opened, clearance), duration),
        ])
        return steps

    def plan_move(self, board, move, capture_index):
        if move.promotion is not None:
            raise ArmPlanningError("ترقية القطع غير مفعّلة حاليًا.")
        moving_piece = board.piece_at(move.from_square)
        if moving_piece is None or moving_piece.color != chess.BLACK:
            raise ArmPlanningError("الذراع مضبوط حاليًا لتحريك قطع Stockfish السوداء فقط.")
        is_capture = board.is_capture(move)
        self.validate()
        requested_duration = int(self.cfg.get("move_ms", 1400))
        if requested_duration < 0 or requested_duration > 120000:
            raise ArmPlanningError("مدة الحركة يجب أن تكون بين 0 و120000 مللي ثانية.")
        duration = max(300, requested_duration)
        steps = []
        next_capture_index = int(capture_index)
        if is_capture:
            if board.is_en_passant(move):
                captured_square = move.to_square + (8 if moving_piece.color == chess.BLACK else -8)
            else:
                captured_square = move.to_square
            if board.piece_at(captured_square) is None:
                raise ArmPlanningError("لم أتمكن من تحديد القطعة المأكولة على الرقعة.")
            capture_pose = self.capture_pose()
            steps.extend(self._pick_place(
                self._board_point(captured_square), self.capture_point(next_capture_index), duration,
                source_pose=self._stored_square_pose(captured_square),
                destination_pose=capture_pose,
            ))

        source = self._board_point(move.from_square)
        destination = self._board_point(move.to_square)
        steps.extend(self._pick_place(
            source, destination, duration,
            source_pose=self._stored_square_pose(move.from_square),
            destination_pose=self._stored_square_pose(move.to_square),
        ))

        if board.is_castling(move):
            rank = chess.square_rank(move.from_square)
            kingside = chess.square_file(move.to_square) > chess.square_file(move.from_square)
            rook_from = chess.square(7 if kingside else 0, rank)
            rook_to = chess.square(5 if kingside else 3, rank)
            steps.extend(self._pick_place(
                self._board_point(rook_from), self._board_point(rook_to), duration,
                source_pose=self._stored_square_pose(rook_from),
                destination_pose=self._stored_square_pose(rook_to),
            ))

        return steps, next_capture_index

    def plan_square_move(self, source_name, destination_name):
        """Plan a single-piece calibration move between two board squares."""
        try:
            source_square = chess.parse_square(str(source_name).strip().lower())
            destination_square = chess.parse_square(str(destination_name).strip().lower())
        except ValueError:
            raise ArmPlanningError("اكتب خانتين صحيحتين مثل e2 وe4.") from None
        if source_square == destination_square:
            raise ArmPlanningError("اختر خانة وصول مختلفة عن خانة البداية.")
        self.validate()
        requested_duration = int(self.cfg.get("move_ms", 1400))
        if requested_duration < 0 or requested_duration > 120000:
            raise ArmPlanningError("مدة الحركة يجب أن تكون بين 0 و120000 مللي ثانية.")
        duration = max(300, requested_duration)
        return self._pick_place(
            self._board_point(source_square), self._board_point(destination_square), duration,
            source_pose=self._stored_square_pose(source_square),
            destination_pose=self._stored_square_pose(destination_square),
        )

    def _stored_square_pose(self, square):
        if square is None:
            return None
        key = chess.square_name(square)
        pose_maps = (self.cfg.get("square_poses", {}),
                     self.cfg.get("square_pose_estimates", {}))
        for pose_map in pose_maps:
            if not isinstance(pose_map, dict):
                continue
            pose = pose_map.get(key)
            if not isinstance(pose, list) or len(pose) != ARM_AXIS_COUNT:
                continue
            try:
                values = [float(value) for value in pose]
            except (TypeError, ValueError):
                continue
            if all(math.isfinite(value)
                   and float(axis["lo"]) <= value <= float(axis["hi"])
                   for value, axis in zip(values, self.cfg["axes"])):
                return values
        return None

    @staticmethod
    def _pose_with_gripper(pose, gripper_angle):
        if not isinstance(pose, list) or len(pose) != 6:
            return None
        values = [float(value) for value in pose]
        values[5] = float(gripper_angle)
        return values


class ArmHardware:
    """Single-worker serial client. All move completion is reported through events."""

    def __init__(self, events):
        self.events = events
        self.jobs = queue.Queue()
        self.ser = None
        self.connected = False
        self.armed = False
        self._write_lock = threading.Lock()
        self._cancel = threading.Event()
        self._command_id = 0
        self.current_angles: list[float] = [float(axis["home"]) for axis in AXIS_DEFAULTS]
        self._thread = threading.Thread(target=self._run, daemon=True, name="ChessArm-serial")
        self._thread.start()

    def connect(self, port, config):
        self.jobs.put(("connect", port, _merge_config(config)))

    def enable(self, config):
        self.jobs.put(("enable", _merge_config(config)))

    def disable(self):
        self.jobs.put(("disable",))

    def configure(self, config):
        self.jobs.put(("configure", _merge_config(config)))

    def disconnect(self):
        self.jobs.put(("disconnect",))

    def move(self, board, move, config, capture_index, request_id):
        self._cancel.clear()
        self.jobs.put(("move", board.copy(stack=True), move, _merge_config(config), capture_index, request_id))

    def move_squares(self, source_name, destination_name, config, request_id):
        """Pick a piece up at one square and set it down at another. Used by the test buttons."""
        self._cancel.clear()
        self.jobs.put(("squares", str(source_name), str(destination_name), _merge_config(config), request_id))

    def jog_axis(self, channel, direction, config, request_id, step=2.0):
        self.jobs.put(("jog", int(channel), -1 if direction < 0 else 1,
                       float(step), _merge_config(config), request_id))

    def set_axis(self, channel, angle, config, request_id):
        self.jobs.put(("set_axis", int(channel), float(angle),
                       _merge_config(config), request_id))

    def set_pose(self, angles, config, request_id, label="pose"):
        self._cancel.clear()
        self.jobs.put(("pose", [float(v) for v in angles], _merge_config(config),
                       request_id, str(label)))

    def stop(self):
        self._cancel.set()
        ser = self.ser
        if ser is not None and ser.is_open:
            try:
                with self._write_lock:
                    self._command_id = (self._command_id % 2000000000) + 1
                    ser.write(f"STOP,{self._command_id}\n".encode("ascii"))
                    ser.flush()
            except Exception:
                pass

    def _write(self, command):
        if self.ser is None or not self.ser.is_open:
            raise RuntimeError("لوحة الذراع غير متصلة.")
        with self._write_lock:
            self.ser.write((command + "\n").encode("ascii"))
            self.ser.flush()

    def _readline(self, timeout=1.0):
        if self.ser is None:
            return ""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            raw = self.ser.readline()
            if raw:
                return raw.decode("ascii", "ignore").strip()
        return ""

    def _wait_ready(self):
        deadline = time.monotonic() + 12.0
        next_hello = 0.0
        while time.monotonic() < deadline:
            now = time.monotonic()
            if now >= next_hello:
                self._write("HELLO")
                next_hello = now + 0.6
            line = self._readline(0.2)
            if line.split(maxsplit=1)[:1] == ["READY"]:
                try:
                    info = validate_ready_line(line)
                except ArmProtocolError as exc:
                    raise RuntimeError(f"تعذر قبول لوحة الذراع: {exc}") from None
                return info
        raise TimeoutError(
            f"لم يصل رد READY fw={ARM_FIRMWARE_VERSION} axes={ARM_AXIS_COUNT} pca=1 من اللوحة خلال 12 ثانية."
        )

    def _expect(self, command, prefix, timeout=4.0):
        self._write(command)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            line = self._readline(min(0.5, max(0.05, deadline - time.monotonic())))
            if not line:
                continue
            if line.startswith("ERR "):
                raise RuntimeError(line)
            if line.startswith(prefix):
                return line
        raise TimeoutError(f"لم يصل تأكيد {prefix} من لوحة الذراع.")

    def _configure_board(self, config):
        validate_axis_map(config["axes"])
        for index, axis in enumerate(config["axes"]):
            command = format_cfg_command(index, axis)
            self._expect(command, "OK CFG ")

    def _execute_plan(self, steps, request_id, move, config):
        axes = config["axes"]
        planned_steps = list(steps)
        home_angles = [float(axis["home"]) for axis in axes]
        for channel, (angle, axis) in enumerate(zip(home_angles, axes)):
            if not math.isfinite(angle) or not float(axis["lo"]) <= angle <= float(axis["hi"]):
                raise ArmPlanningError(f"زاوية HOME للقناة CH{channel} خارج حدود الحركة.")
        last_angles = planned_steps[-1][0] if planned_steps else self.current_angles
        if any(abs(float(target) - float(home)) > 0.05
               for target, home in zip(last_angles, home_angles)):
            planned_steps.append((home_angles, 0))
        total = len(planned_steps)
        for index, (angles, duration) in enumerate(planned_steps, start=1):
            if self._cancel.is_set():
                raise RuntimeError("تم إيقاف حركة الذراع.")
            self._command_id = (self._command_id % 2000000000) + 1
            command_id = self._command_id
            speed = max(1.0, min(100.0, float(config.get("move_speed_dps", 50.0))))
            delta = max((abs(float(target) - current) for target, current in
                         zip(angles, self.current_angles)), default=0.0)
            duration = max(100, min(120000, int(math.ceil(delta * 1000.0 / speed))))
            command = format_pose_command(command_id, duration, angles, axes)
            ack = self._expect(command, f"ACK,{command_id},POSE,", timeout=5.0)
            try:
                expected = int(ack.split(",")[3]) / 1000.0
            except (IndexError, ValueError):
                expected = max(1.0, duration / 1000.0)
            deadline = time.monotonic() + max(10.0, expected + 8.0)
            while time.monotonic() < deadline:
                if self._cancel.is_set():
                    raise RuntimeError("تم إيقاف حركة الذراع.")
                line = self._readline(0.25)
                if line == f"DONE,{command_id}":
                    self.events.put(("arm_progress", request_id, index, total, move.uci()))
                    break
                if line.startswith("ERR "):
                    raise RuntimeError(line)
            else:
                raise TimeoutError(f"انتهت مهلة تنفيذ الخطوة {index}/{total}.")
            self.current_angles = [float(angle) for angle in angles]

    def _run(self):
        while True:
            job = self.jobs.get()
            kind = job[0]
            link_lock = None
            try:
                if kind == "connect":
                    if serial is None:
                        raise RuntimeError("مكتبة pyserial غير مثبتة. ثبّتي requirements.txt.")
                    _, port, config = job
                    self._close_serial()
                    self.ser = GamePanelArm(port, 460800)
                    link_lock = self.ser.link.operation_lock
                    link_lock.acquire()
                    ready_info = self._wait_ready()
                    enabled_mask = int(ready_info["enabled"])
                    full_mask = (1 << len(config["axes"])) - 1
                    if enabled_mask == 0:
                        self._configure_board(config)
                        self.armed = False
                    elif enabled_mask == full_mask:
                        # The bridge may enable the arm before the app opens.
                        # Never rewrite live servo calibration while torque is on.
                        self.current_angles = [float(axis["home"]) for axis in config["axes"]]
                        self.armed = True
                    else:
                        raise RuntimeError(
                            f"وصلت الذراع وبعض المحاور فقط مفعّلة ({enabled_mask}/{full_mask}). "
                            "عطّلها كلها ثم أعد الاتصال."
                        )
                    self.connected = True
                    message = ("اتصلت اللوحة؛ المحاور مفعّلة مسبقًا." if self.armed else
                               "اتصلت اللوحة وحُمّلت المعايرة. شغّل المحركات عند الحاجة.")
                    self.events.put(("arm_connected", True, port, message, self.armed))
                elif kind == "enable":
                    _, config = job
                    for index, axis in enumerate(config["axes"]):
                        self._command_id = (self._command_id % 2000000000) + 1
                        channel = int(axis["channel"])
                        angle = float(axis["home"])
                        if not float(axis["lo"]) <= angle <= float(axis["hi"]):
                            raise RuntimeError(f"زاوية البداية للقناة CH{channel} خارج حدود المعايرة.")
                        self._write(format_set_channel_command(
                            self._command_id, channel, angle, float(axis.get("vmax", 30.0))))
                    self._expect("EN", "OK EN", timeout=8.0)
                    self.current_angles = [float(axis["home"]) for axis in config["axes"]]
                    self.armed = True
                    self.events.put(("arm_armed", True, "تم تشغيل عزم المحركات."))
                elif kind == "jog":
                    _, channel, direction, step, config, request_id = job
                    if not self.connected or not self.armed:
                        raise RuntimeError("شغّل المحركات قبل اختبار المفصل.")
                    if channel < 0 or channel >= len(config["axes"]):
                        raise RuntimeError("اختيار المفصل غير صالح.")
                    axis = config["axes"][channel]
                    current = self.current_angles[channel]
                    target = current + direction * step
                    lo, hi = float(axis["lo"]), float(axis["hi"])
                    if target < lo or target > hi:
                        raise RuntimeError(f"توقفت الخطوة عند حد المحور CH{channel}: {lo:g}° إلى {hi:g}°.")
                    self._command_id = (self._command_id % 2000000000) + 1
                    command_id = self._command_id
                    command = format_set_channel_command(command_id, channel, target, 5.0)
                    self._expect(command, f"ACK,{command_id},SET,CH{channel},", timeout=4.0)
                    deadline = time.monotonic() + 8.0
                    while time.monotonic() < deadline:
                        line = self._readline(0.25)
                        if line == f"DONE,{command_id}":
                            self.current_angles[channel] = target
                            self.events.put(("arm_jog_done", request_id, channel, target, None))
                            break
                        if line.startswith("ERR "):
                            raise RuntimeError(line)
                    else:
                        self.stop()
                        raise TimeoutError(f"انتهت مهلة اختبار CH{channel}؛ أرسلت أمر إيقاف.")
                elif kind == "set_axis":
                    _, channel, angle, config, request_id = job
                    if not self.connected or not self.armed:
                        raise RuntimeError("اتصل بالذراع وشغّل المحركات أولًا.")
                    if channel < 0 or channel >= len(config["axes"]):
                        raise RuntimeError("اختيار المفصل غير صالح.")
                    axis = config["axes"][channel]
                    angle = float(angle)
                    if not float(axis["lo"]) <= angle <= float(axis["hi"]):
                        raise RuntimeError(f"الزاوية خارج حدود CH{channel}.")
                    speed = max(1.0, float(config.get("move_speed_dps", 50.0)))
                    self._command_id = (self._command_id % 2000000000) + 1
                    cid = self._command_id
                    self._expect(format_set_channel_command(cid, channel, angle, speed),
                                 f"ACK,{cid},SET,CH{channel},", timeout=4.0)
                    deadline = time.monotonic() + 15.0
                    while time.monotonic() < deadline:
                        line = self._readline(0.25)
                        if line == f"DONE,{cid}":
                            self.current_angles[channel] = angle
                            self.events.put(("arm_axis_set", request_id, channel, angle, None))
                            break
                        if line.startswith("ERR "):
                            raise RuntimeError(line)
                    else:
                        raise TimeoutError(f"انتهت مهلة تحريك CH{channel}.")
                elif kind == "pose":
                    _, angles, config, request_id, label = job
                    if not self.connected or not self.armed:
                        raise RuntimeError("اتصل بالذراع وشغّل المحركات أولًا.")
                    for channel, (angle, axis) in enumerate(zip(angles, config["axes"])):
                        if not float(axis["lo"]) <= angle <= float(axis["hi"]):
                            raise RuntimeError(f"الزاوية المطلوبة لـ CH{channel} خارج الحدود.")
                    speed = max(1.0, min(100.0, float(config.get("move_speed_dps", 50.0))))
                    delta = max((abs(a - b) for a, b in zip(angles, self.current_angles)), default=0.0)
                    duration = max(100, min(120000, int(math.ceil(delta * 1000.0 / speed))))
                    self._command_id = (self._command_id % 2000000000) + 1
                    cid = self._command_id
                    self._expect(format_pose_command(cid, duration, angles, config["axes"]),
                                 f"ACK,{cid},POSE,", timeout=5.0)
                    deadline = time.monotonic() + duration / 1000.0 + 10.0
                    while time.monotonic() < deadline:
                        line = self._readline(0.25)
                        if line == f"DONE,{cid}":
                            self.current_angles = list(angles)
                            self.events.put(("arm_pose_done", request_id, label, None))
                            break
                        if line.startswith("ERR "):
                            raise RuntimeError(line)
                    else:
                        raise TimeoutError(f"انتهت مهلة وضع {label}.")
                elif kind == "disable":
                    self._expect("DIS", "OK DIS", timeout=5.0)
                    self.armed = False
                    self.events.put(("arm_armed", False, "تم تحرير المحركات."))
                elif kind == "configure":
                    _, config = job
                    if self.armed:
                        raise RuntimeError("حرّر المحركات قبل تطبيق معايرة جديدة.")
                    self._configure_board(config)
                    self.events.put(("arm_configured", True, "تم تحميل معايرة القنوات."))
                elif kind == "disconnect":
                    self._close_serial()
                    self.events.put(("arm_connected", False, "", "تم فصل لوحة الذراع."))
                elif kind == "squares":
                    _, source_name, destination_name, config, request_id = job
                    if not self.connected or not self.armed:
                        raise RuntimeError("اتصل بالذراع وشغّل المحركات أولًا.")
                    steps = ArmPlanner(config).plan_square_move(source_name, destination_name)
                    source_square = chess.parse_square(str(source_name).strip().lower())
                    destination_square = chess.parse_square(str(destination_name).strip().lower())
                    probe = chess.Move(source_square, destination_square)
                    try:
                        self._execute_plan(steps, request_id, probe, config)
                    except Exception as exc:
                        self.stop()
                        self.events.put(("arm_move_done", request_id, probe.uci(), 0, str(exc), True))
                        continue
                    self.events.put(("arm_move_done", request_id, probe.uci(), 0, None, False))
                elif kind == "move":
                    _, board, move, config, capture_index, request_id = job
                    if not self.connected or not self.armed:
                        raise RuntimeError("اتصل بالذراع وشغّل المحركات أولًا.")
                    try:
                        steps, next_capture = ArmPlanner(config).plan_move(board, move, capture_index)
                    except Exception as exc:
                        self.events.put(("arm_move_done", request_id, move.uci(), capture_index, str(exc), False))
                        continue
                    try:
                        self._execute_plan(steps, request_id, move, config)
                    except Exception as exc:
                        self.stop()
                        self.events.put(("arm_move_done", request_id, move.uci(), capture_index, str(exc), True))
                        continue
                    self.events.put(("arm_move_done", request_id, move.uci(), next_capture, None, False))
            except Exception as exc:
                if kind == "connect":
                    self._close_serial()
                    self.events.put(("arm_connected", False, "", str(exc)))
                elif kind == "enable":
                    self.armed = False
                    self.events.put(("arm_armed", False, str(exc)))
                elif kind == "disable":
                    self.events.put(("arm_armed", self.armed, str(exc)))
                elif kind == "configure":
                    self.events.put(("arm_configured", False, str(exc)))
                elif kind == "move":
                    request_id = job[-1]
                    self.events.put(("arm_move_done", request_id, job[2].uci(), job[4], str(exc), False))
                elif kind == "squares":
                    request_id = job[-1]
                    label = f"{job[1]}{job[2]}"
                    self.events.put(("arm_move_done", request_id, label, 0, str(exc), False))
                elif kind == "jog":
                    self.events.put(("arm_jog_done", job[-1], job[1], None, str(exc)))
                elif kind == "set_axis":
                    self.events.put(("arm_axis_set", job[-1], job[1], None, str(exc)))
                elif kind == "pose":
                    self.events.put(("arm_pose_done", job[-2], job[-1], str(exc)))
            finally:
                if link_lock is not None:
                    link_lock.release()

    def _close_serial(self):
        self.connected = False
        self.armed = False
        if self.ser is not None:
            try:
                self.ser.close()
            except Exception:
                pass
            self.ser = None
