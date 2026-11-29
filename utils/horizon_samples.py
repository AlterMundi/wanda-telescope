"""Validate the public image geometry of a selected private horizon survey."""

from sys import float_info


SCHEMA = "wanda.horizon-samples/v1"
PROJECTION_SCHEMA = "wanda.fixed-zenith-projection/v1"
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


def finite_code(value):
    return type(value) in (int, float) and -float_info.max <= value <= float_info.max


def validate_zenith_projection(projection):
    if not isinstance(projection, dict) or set(projection) != {
        "schema", "projection", "azimuth_sign", "north_image_bearing_deg", "radial_scale_px", "max_check_error_px",
    }:
        raise ValueError("Invalid surveyed zenith projection")
    bearing, scale, error = (projection[key] for key in (
        "north_image_bearing_deg", "radial_scale_px", "max_check_error_px",
    ))
    if (
        projection["schema"] != PROJECTION_SCHEMA or projection["projection"] not in ("ARC", "ZEA")
        or type(projection["azimuth_sign"]) is not int or projection["azimuth_sign"] not in (-1, 1)
        or not all(map(finite_code, (bearing, scale, error)))
        or not 0 <= bearing < 360 or scale <= 0 or error < 0
    ):
        raise ValueError("Invalid surveyed zenith projection")


def projection_from_survey(report):
    trial = report.get("projection_trial")
    if not report.get("fixed_pose_id") or not isinstance(trial, dict) or trial.get("state") != "checked":
        return None
    if trial.get("schema") != "wanda.zenith-projection-trial/v1" or not isinstance(trial.get("candidates"), list):
        raise ValueError("Invalid checked zenith projection trial")
    accepted = [item for item in trial["candidates"] if isinstance(item, dict) and item.get("within_error_bounds") is True]
    if len(accepted) != 1 or accepted[0].get("azimuth_sign") != trial.get("selected_sign"):
        raise ValueError("The checked trial must select one surveyed projection orientation")
    candidate = accepted[0]
    scores = candidate.get("max_error_px")
    bounds = trial.get("max_allowed_error_px")
    if not isinstance(scores, dict) or not isinstance(bounds, dict) or any(
        not finite_code(scores.get(role)) or not finite_code(bounds.get(role)) or not 0 <= scores[role] <= bounds[role]
        for role in ("fit", "check")
    ):
        raise ValueError("A selected projection must fit within the surveyed error bounds")
    result = {
        "schema": PROJECTION_SCHEMA, "projection": trial.get("projection"),
        "azimuth_sign": candidate.get("azimuth_sign"), "north_image_bearing_deg": candidate.get("north_image_bearing_deg"),
        "radial_scale_px": candidate.get("radial_scale_px"), "max_check_error_px": scores["check"],
    }
    validate_zenith_projection(result)
    return result
