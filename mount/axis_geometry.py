"""Shared mechanical datums for clearance and static loads."""

import math


def dec_axis_offset_yz_mm(envelope):
    """Return the DEC axis offset in the unrotated RA carrier frame."""
    offset = envelope.get("dec_axis_offset_yz_mm", [0, 0])
    if not isinstance(offset, list) or len(offset) != 2 or not all(
        type(value) in (int, float) and math.isfinite(value) for value in offset
    ):
        raise ValueError("Select two finite DEC axis offset coordinates [Y, Z] in millimetres")
    return offset
