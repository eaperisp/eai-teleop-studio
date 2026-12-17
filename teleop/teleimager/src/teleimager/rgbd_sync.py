"""Shared by the RealSense capture process and Unitask, independent of host clocks."""

MAX_SKEW_US = 1_000_000 // (2 * 30)
_PERIOD_US = 1 << 32  # RealSense device timestamps wrap at 32 bits.


def timing(depth_us: int, color_us: int, color_sequence: int) -> dict[str, int]:
    if (any(type(value) is not int for value in (depth_us, color_us, color_sequence))
            or min(depth_us, color_us) <= 0 or color_sequence < 0):
        raise ValueError("Missing sensor timestamp or frame number")
    skew = abs(depth_us - color_us)
    if max(depth_us, color_us) < _PERIOD_US:
        skew = min(skew, _PERIOD_US - skew)
    if skew > MAX_SKEW_US:
        raise ValueError("RGB-D exposure skew exceeds half a frame")
    return dict(depth_us=depth_us, color_us=color_us, color_sequence=color_sequence,
                skew_us=skew, limit_us=MAX_SKEW_US)


def validate_sync(sync):
    if not isinstance(sync, dict) or any(type(v) is not int for v in sync.values()):
        raise ValueError("Missing RGB-D pairing metadata")
    expected = timing(sync.get("depth_us"), sync.get("color_us"), sync.get("color_sequence"))
    if sync != expected:
        raise ValueError("Inconsistent RGB-D pairing metadata")
    return expected
