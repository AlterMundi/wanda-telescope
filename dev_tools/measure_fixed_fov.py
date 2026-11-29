"""Reduce a surveyed field-of-view trial for a zenith-facing WANDA camera."""

import argparse
from hashlib import sha256
import math
from pathlib import Path

from PIL import Image

from dev_tools.export_pi_observation import load_object, optics_profile
from utils.horizon_samples import AXIS_BEARINGS, BEARINGS
from utils.observation import OBSERVATION_ID, SHA256_HEX, manifest_bytes
from utils.observation_files import load_archive, read_archive_file


MAX_SELECTION_BYTES = 64 * 1024


def selected_id(value, label):
    if not isinstance(value, str) or not OBSERVATION_ID.fullmatch(value):
        raise ValueError(f"Select a valid {label} ID")
    return value


def finite_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def image_position(value, width, height, label):
    if not isinstance(value, list) or len(value) != 2 or not all(finite_number(x) for x in value):
        raise ValueError(f"Select a finite [x, y] for {label}")
    x, y = value
    if not (0 <= x <= width - 1 and 0 <= y <= height - 1):
        raise ValueError(f"{label} must lie within the selected JPEG")
    return x, y


def radial_point(value, *, image_size, zenith, direction, tolerance, label):
    x, y = image_position(value, *image_size, label)
    dx, dy = x - zenith[0], y - zenith[1]
    along = dx * direction[0] + dy * direction[1]
    cross = abs(dx * direction[1] - dy * direction[0])
    if along <= 0 or cross > tolerance or math.atan2(cross, along) >= math.pi / 8:
        raise ValueError(f"{label} must lie on the marked image ray within the selected tolerance")
    return {
        "xy_px": value, "radius_px": math.hypot(dx, dy), "cross_ray_offset_px": cross,
        "frame_margin_px": min(x, y, image_size[0] - 1 - x, image_size[1] - 1 - y),
    }


def measure_ray(item, image_size, zenith, tolerance):
    bearing = item.get("bearing_deg")
    if type(bearing) is not int or bearing not in BEARINGS:
        raise ValueError("Ray bearing must be a multiple of 45° from 0° through 315°")
    visible, outside = item.get("visible_altitude_deg"), item.get("outside_altitude_deg")
    if not all(finite_number(value) for value in (visible, outside)) or not -90 <= outside < visible < 90:
        raise ValueError(f"Ray {bearing}° needs surveyed visible and lower outside altitudes")

    angle = math.radians(bearing)
    direction = (math.cos(angle), math.sin(angle))
    geometry = {"image_size": image_size, "zenith": zenith, "direction": direction, "tolerance": tolerance}
    visible_point = radial_point(item.get("visible_xy"), **geometry, label=f"visible point at {bearing}°")
    horizon = item.get("horizon_xy")
    result = {
        "bearing_deg": bearing,
        "visible_altitude_deg": visible, "outside_altitude_deg": outside,
        "visible": visible_point,
        "horizon": "outside_bracket" if outside >= 0 else "unrecorded",
    }
    if horizon is not None:
        if visible > 0 or outside >= 0:
            raise ValueError(f"Ray {bearing}° has a horizon match inconsistent with its altitude bracket")
        result["horizon"] = "visible"
        result["horizon_point"] = radial_point(horizon, **geometry, label=f"horizon point at {bearing}°")
    return result


def axis_bracket(first, second):
    # Both surveyed rays are in one vertical plane on opposite sides of zenith.
    return {
        "visible_span_deg": 180 - first["visible_altitude_deg"] - second["visible_altitude_deg"],
        "outside_span_deg": 180 - first["outside_altitude_deg"] - second["outside_altitude_deg"],
    }


def measure_selection(root, selection):
    node = selected_id(selection.get("node_id"), "node")
    setup = selected_id(selection.get("optics_setup_id"), "optics setup")
    kind = selection.get("provenance")
    if kind not in ("physical", "simulated"):
        raise ValueError("Select physical or simulated provenance")
    if selection.get("assembly") not in ("bare", "enclosed"):
        raise ValueError("Select bare or enclosed optics")
    survey = selection.get("survey_method")
    if not isinstance(survey, str) or not survey.strip():
        raise ValueError("Describe the method for surveying target angles and verifying the outside sighting")
    path, digest = selection.get("bundle"), selection.get("manifest_sha256")
    if not isinstance(path, str) or not path or not isinstance(digest, str) or not SHA256_HEX.fullmatch(digest):
        raise ValueError("Select a calibration bundle and its exact manifest_sha256")
    _, observation, _ = load_archive(root / path, node, digest)
    if observation["provenance"]["kind"] != kind:
        raise ValueError("Calibration provenance differs from the selected observation")

    image = observation["image"]
    size = image["width_px"], image["height_px"]
    zenith = image_position(selection.get("zenith_xy"), *size, "the surveyed zenith")
    tolerance = selection.get("cross_ray_tolerance_px")
    if not finite_number(tolerance) or tolerance <= 0:
        raise ValueError("Select a positive cross_ray_tolerance_px")
    rays = selection.get("rays")
    if not isinstance(rays, list) or not all(isinstance(item, dict) for item in rays):
        raise ValueError("Select surveyed image rays")

    results = {}
    for item in rays:
        measurement = measure_ray(item, size, zenith, tolerance)
        bearing = measurement["bearing_deg"]
        if bearing in results:
            raise ValueError(f"Ray bearing {bearing}° was selected more than once")
        results[bearing] = measurement
    if not AXIS_BEARINGS <= results.keys():
        raise ValueError("The field-of-view axes need 0°, 90°, 180° and 270° sightings")

    axes = {"horizontal": axis_bracket(results[0], results[180]), "vertical": axis_bracket(results[90], results[270])}
    visible_horizon = [item["horizon_point"] for item in results.values() if item["horizon"] == "visible"]
    report = {
        "schema": "wanda.fixed-fov/v1", "node_id": node, "optics_setup_id": setup,
        "assembly": selection["assembly"], "survey_method": survey, "provenance": kind,
        "capture_id": observation["capture_id"], "manifest_sha256": digest, "image_sha256": image["sha256"],
        "image_size_px": size, "zenith_xy_px": zenith, "cross_ray_tolerance_px": tolerance,
        "axes": axes,
        "field_of_view": {
            "horizontal_deg": axes["horizontal"]["visible_span_deg"],
            "vertical_deg": axes["vertical"]["visible_span_deg"],
            "method": "Surveyed visible lower bounds along the horizontal and vertical image axes through zenith",
        },
        "horizon": {
            "measured_bearings": len(results), "visible_bearings": len(visible_horizon),
            "all_eight_sampled_positions_visible": len(visible_horizon) == len(BEARINGS),
            "radius_range_px": [min(p["radius_px"] for p in visible_horizon), max(p["radius_px"] for p in visible_horizon)]
            if visible_horizon else None,
            "min_frame_margin_px": min((p["frame_margin_px"] for p in visible_horizon), default=None),
        },
        "rays": [results[key] for key in sorted(results)],
    }
    archived_setup = observation["provenance"].get("optics_setup_id")
    if archived_setup is not None and archived_setup != setup:
        raise ValueError("The survey optics setup differs from the selected observation")
    profile = optics_profile(observation)
    if archived_setup == setup and profile is not None:
        report["optics_profile"] = profile
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("selection", type=Path, help="Private survey JSON tied to a selected calibration JPEG")
    args = parser.parse_args()
    try:
        path = args.selection.resolve(strict=True)
        raw = read_archive_file(path, MAX_SELECTION_BYTES)
        report = measure_selection(path.parent, load_object(raw, "Fixed-camera optics survey"))
        report["selection_sha256"] = sha256(raw).hexdigest()
        output = manifest_bytes(report).decode()
    except (OSError, ValueError, KeyError, TypeError, OverflowError, Image.DecompressionBombError) as error:
        parser.exit(1, f"{error}\n")
    print(output, end="")


if __name__ == "__main__":
    main()
