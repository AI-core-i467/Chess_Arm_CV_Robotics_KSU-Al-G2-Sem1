"""Shared serial contract for the ESP32 arm firmware and Python clients."""

from __future__ import annotations

ARM_BAUD = 115200
ARM_FIRMWARE_VERSION = 11
ARM_AXIS_COUNT = 6
ARM_CHANNELS = tuple(range(ARM_AXIS_COUNT))
ARM_AXIS_ORDER_ID = "base_shoulder_elbow_wrist_rotate_wrist_tilt_gripper"
ARM_AXIS_NAMES = ("القاعدة", "الكتف", "الكوع", "دوران الرسغ", "ميل الرسغ", "القبضة")
ARM_HOME_ANGLES = (90.0, 180.0, 180.0, 90.0, 0.0, 90.0)


class ArmProtocolError(ValueError):
    """Raised when a connected board does not match the supported arm protocol."""


def format_cfg_command(index: int, axis: dict) -> str:
    """Build a per-axis calibration command used by both Python apps."""
    if int(axis.get("channel", index)) != index:
        raise ArmProtocolError("Calibration rows are fixed to the matching PCA channel.")
    return "CFG CH{} {} {} {:.2f} {:.2f} {:.2f} {} {:.2f} {:.2f}".format(
        index, int(axis["us0"]), int(axis["us180"]), float(axis["lo"]), float(axis["hi"]),
        float(axis["home"]), int(axis["inv"]), float(axis["vmax"]), float(axis["acc"]),
    )


def format_set_channel_command(command_id: int, channel: int, angle: float,
                               speed_deg_s: float = 30.0) -> str:
    """Build an unambiguous single-output command with a reply correlation id."""
    index = channel_name_index(channel)
    speed = max(0.0, min(100.0, float(speed_deg_s)))
    return f"SET,{int(command_id)},CH{index},{float(angle):.1f},{speed:.1f}"


def channel_name_index(channel: int) -> int:
    """Normalize a channel value to the supported zero-based range."""
    index = int(channel)
    if index not in ARM_CHANNELS:
        raise ArmProtocolError("PCA channel must be CH0..CH5.")
    return index


def format_pose_command(command_id: int, duration_ms: int,
                        angles: list[float | None], axes: list[dict]) -> str:
    """Build a named-channel multi-axis target; '-' leaves a channel unchanged."""
    if len(angles) != ARM_AXIS_COUNT:
        raise ArmProtocolError(f"Expected {ARM_AXIS_COUNT} angles; got {len(angles)}")
    validate_axis_map(axes)
    by_channel: list[str | None] = [None] * ARM_AXIS_COUNT
    for angle, axis in zip(angles, axes):
        channel = channel_name_index(axis["channel"])
        by_channel[channel] = "-" if angle is None else f"{float(angle):.2f}"
    fields = ",".join(f"CH{channel}={by_channel[channel]}" for channel in ARM_CHANNELS)
    return f"POSE,{int(command_id)},{int(duration_ms)},{fields}"


def validate_axis_map(axes: list[dict]) -> None:
    """Require a one-to-one map between six logical joints and CH0..CH5."""
    if len(axes) != ARM_AXIS_COUNT:
        raise ArmProtocolError(f"Expected {ARM_AXIS_COUNT} axis settings; got {len(axes)}")
    try:
        channels = [int(axis["channel"]) for axis in axes]
    except (KeyError, TypeError, ValueError):
        raise ArmProtocolError("Each joint needs a valid PCA channel.") from None
    if channels != list(ARM_CHANNELS):
        raise ArmProtocolError("PCA outputs are fixed directly: joint index 0 uses CH0 through index 5 uses CH5.")


def validate_ready_line(line: str) -> dict[str, str] | None:
    """Parse READY and require the exact firmware, axis count, and PCA detection.

    Returns ``None`` for non-READY lines. Both Python apps use this check so
    they cannot disagree about whether the same board is safe to control.
    """
    parts = line.strip().split()
    if not parts or parts[0] != "READY":
        return None

    info: dict[str, str] = {}
    for token in parts[1:]:
        if "=" in token:
            key, value = token.split("=", 1)
            info[key] = value

    try:
        firmware = int(info.get("fw", "-1"))
        axes = int(info.get("axes", "-1"))
        enabled = int(info.get("enabled", "-1"))
    except ValueError:
        raise ArmProtocolError(f"READY header is malformed: {line.strip()}") from None

    if firmware != ARM_FIRMWARE_VERSION or axes != ARM_AXIS_COUNT:
        raise ArmProtocolError(
            f"Expected fw={ARM_FIRMWARE_VERSION} axes={ARM_AXIS_COUNT}; got {line.strip()}"
        )
    if info.get("pca") != "1":
        raise ArmProtocolError("PCA9685 was not detected at I2C address 0x40 (pca=1 required).")
    if enabled < 0 or enabled >= (1 << ARM_AXIS_COUNT):
        raise ArmProtocolError(f"READY header has an invalid enabled-axis mask: {line.strip()}")
    return info
