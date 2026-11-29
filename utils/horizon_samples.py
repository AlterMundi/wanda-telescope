"""Validate the public image geometry of a selected private horizon survey."""

SCHEMA = "wanda.horizon-samples/v1"
BEARINGS = frozenset(range(0, 360, 45))
AXIS_BEARINGS = frozenset((0, 90, 180, 270))
STATES = frozenset(("visible", "outside_bracket", "unrecorded"))


def within_image(point, width, height):
    return isinstance(point, list) and len(point) == 2 and all(
        type(value) in (int, float) and 0 <= value <= bound
        for value, bound in zip(point, (width - 1, height - 1))
    )


def validate_horizon_samples(geometry, width, height):
    if (
        not isinstance(geometry, dict) or set(geometry) != {"schema", "zenith_xy_px", "samples"}
        or geometry["schema"] != SCHEMA or not within_image(geometry["zenith_xy_px"], width, height)
        or not isinstance(geometry["samples"], list) or len(geometry["samples"]) > len(BEARINGS)
    ):
        raise ValueError("Invalid surveyed horizon geometry for the selected image")
    bearings = []
    for sample in geometry["samples"]:
        if not isinstance(sample, dict):
            raise ValueError("Invalid surveyed horizon sample")
        bearing, state, point = (sample.get(key) for key in ("image_bearing_deg", "state", "xy_px"))
        if (
            set(sample) != {"image_bearing_deg", "state", "xy_px"}
            or type(bearing) is not int or bearing not in BEARINGS or not isinstance(state, str) or state not in STATES
            or (not within_image(point, width, height) if state == "visible" else point is not None)
        ):
            raise ValueError("Invalid surveyed horizon sample")
        bearings.append(bearing)
    if bearings != sorted(set(bearings)) or not AXIS_BEARINGS.issubset(bearings):
        raise ValueError("Select distinct surveyed bearings including all four image axes")


def geometry_from_survey(report, width, height):
    # Older records may pin extents without point-level geometry.
    if "rays" not in report and "zenith_xy_px" not in report:
        return None
    if report["image_size_px"] != [width, height] or not isinstance(report["rays"], list):
        raise ValueError("The horizon survey must match the selected image dimensions")
    samples = []
    for ray in report["rays"]:
        state = ray["horizon"]
        samples.append({
            "image_bearing_deg": ray["bearing_deg"], "state": state,
            "xy_px": ray["horizon_point"]["xy_px"] if state == "visible" else None,
        })
    result = {"schema": SCHEMA, "zenith_xy_px": report["zenith_xy_px"], "samples": samples}
    validate_horizon_samples(result, width, height)
    return result
