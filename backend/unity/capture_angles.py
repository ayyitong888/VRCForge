"""Named scene-view angles shared by capture planning and multi-image audits."""

from typing import Any


ANGLE_CAMERA_ROTATIONS: dict[str, tuple[float, float, float]] = {
    "front":      ( 0.0,   0.0,  0.0),
    "side_left":  ( 0.0,  90.0,  0.0),
    "side_right": ( 0.0, -90.0,  0.0),
    "back":       ( 0.0, 180.0,  0.0),
    "bottom":    (-90.0,   0.0,  0.0),
}


def normalize_capture_angles(raw_angles: Any) -> list[str]:
    if not isinstance(raw_angles, list) or not raw_angles:
        raise RuntimeError("Screenshot capture angles must be a non-empty list.")
    normalized: list[str] = []
    for raw_angle in raw_angles:
        if not isinstance(raw_angle, str):
            raise RuntimeError("Screenshot capture angles must be strings.")
        angle = raw_angle.strip().lower()
        if angle not in ANGLE_CAMERA_ROTATIONS:
            raise RuntimeError(f"Unsupported screenshot capture angle: {angle or '<empty>'}.")
        if angle in normalized:
            raise RuntimeError(f"Duplicate screenshot capture angle: {angle}.")
        normalized.append(angle)
    if len(normalized) > 5:
        raise RuntimeError("Screenshot capture supports at most five unique angles.")
    return normalized
