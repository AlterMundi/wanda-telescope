"""Reduce a surveyed field-of-view trial for a zenith-facing WANDA camera."""

import argparse
import cmath
from hashlib import sha256
import math
from pathlib import Path
from typing import NamedTuple

from PIL import Image

from dev_tools.export_pi_observation import OPTICAL_ASSEMBLIES, load_object, optics_profile, selected_optical_assembly
from utils.horizon_samples import AXIS_BEARINGS, BEARINGS
from utils.observation import OBSERVATION_ID, SHA256_HEX, manifest_bytes
from utils.observation_files import load_archive, read_archive_file


MAX_SELECTION_BYTES = 64 * 1024


class ProjectionTarget(NamedTuple):
    marker: str
    role: str
    azimuth_deg: float
    altitude_deg: float
    measured_offset: complex
    radial_basis: complex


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


def measure_ray(item, image_size, zenith, tolerance, altitude_uncertainty=0):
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
        "horizon": "outside_bracket" if outside >= altitude_uncertainty else "unrecorded",
    }
    if horizon is not None:
        if visible > 0 or outside >= 0:
            raise ValueError(f"Ray {bearing}° has a horizon match inconsistent with its altitude bracket")
        result["horizon"] = "visible"
        result["horizon_point"] = radial_point(horizon, **geometry, label=f"horizon point at {bearing}°")
    return result


def axis_bracket(first, second, altitude_uncertainty=None):
    # Both surveyed rays are in one vertical plane on opposite sides of zenith.
    window = {
        "visible_span_deg": 180 - first["visible_altitude_deg"] - second["visible_altitude_deg"],
        "outside_span_deg": 180 - first["outside_altitude_deg"] - second["outside_altitude_deg"],
    }
    if altitude_uncertainty is not None:
        window.update({
            "visible_span_lower_bound_deg": 180 - sum(min(90, ray["visible_altitude_deg"] + altitude_uncertainty)
                                                     for ray in (first, second)),
            "outside_span_upper_bound_deg": 180 - sum(max(-90, ray["outside_altitude_deg"] - altitude_uncertainty)
                                                     for ray in (first, second)),
        })
    return window


def horizon_summary(results):
    visible = sorted(bearing for bearing, ray in results.items() if ray["horizon"] == "visible")
    marks = [results[bearing]["horizon_point"] for bearing in visible]
    gaps = [end - start for start, end in zip(visible, [*visible[1:], visible[0] + 360])] if visible else []
    return {
        "measured_bearings": len(results), "visible_bearings": len(visible),
        "all_eight_sampled_positions_visible": len(visible) == len(BEARINGS),
        "unmeasured_bearings_deg": sorted(BEARINGS - results.keys()),
        "unrecorded_horizon_bearings_deg": sorted(key for key, ray in results.items() if ray["horizon"] == "unrecorded"),
        "outside_horizon_bearings_deg": sorted(key for key, ray in results.items() if ray["horizon"] == "outside_bracket"),
        "largest_gap_between_visible_marks_deg": max(gaps) if gaps else None,
        "radius_range_px": [min(p["radius_px"] for p in marks), max(p["radius_px"] for p in marks)] if marks else None,
        "min_frame_margin_px": min((p["frame_margin_px"] for p in marks), default=None),
    }


def fit_zenith_projection(selection, size, zenith):
    """Fit a selected radial law and check it on separate surveyed targets."""
    code = selection.get("projection")
    limits = {role: selection.get(f"max_{role}_error_px") for role in ("fit", "check")}
    if code not in ("ARC", "ZEA") or any(not finite_number(limit) or limit <= 0 for limit in limits.values()):
        raise ValueError("Select ARC or ZEA with positive pixel error bounds for fit and check targets")
    targets = selection.get("targets")
    if not isinstance(targets, list) or not all(isinstance(item, dict) for item in targets):
        raise ValueError("Select separate surveyed fit and check targets")
    center = complex(*zenith)
    observations = []
    for item in targets:
        target = selected_id(item.get("id"), "projection target")
        role, azimuth, altitude = (item.get(key) for key in ("role", "true_azimuth_deg", "altitude_deg"))
        if role not in ("fit", "check") or not all(map(finite_number, (azimuth, altitude))) or not (0 <= azimuth < 360 and 0 <= altitude < 90):
            raise ValueError("Use true azimuth clockwise from north and altitude from 0° to below zenith")
        measured = complex(*image_position(item.get("xy"), *size, target)) - center
        if not measured:
            raise ValueError("A projection target with a nonzero zenith distance must differ from the surveyed zenith")
        zenith_rad = math.radians(90 - altitude)
        radius = zenith_rad if code == "ARC" else 2 * math.sin(zenith_rad / 2)
        basis = cmath.rect(radius, math.radians(azimuth))
        observations.append(ProjectionTarget(target, role, azimuth, altitude, measured, basis))
    if any(len({getattr(row, field) for row in observations}) != len(observations)
           for field in ("marker", "measured_offset", "radial_basis")):
        raise ValueError("Each fit and check target needs a distinct ID, pixel and sky direction")
    data = {role: [row for row in observations if row.role == role] for role in limits}
    if len(data["fit"]) < 3 or len(data["check"]) < 2:
        raise ValueError("Use at least three fit targets and two independent check targets")

    def fit_direction(sign):
        def oriented(basis):
            return basis if sign == 1 else basis.conjugate()

        # Least-squares scale and rotation for one direction of increasing azimuth.
        denominator = sum(abs(row.radial_basis) ** 2 for row in data["fit"])
        coefficient = sum(row.measured_offset * oriented(row.radial_basis).conjugate()
                          for row in data["fit"]) / denominator
        rows = []
        for target, role, azimuth, altitude, measured, basis in observations:
            projected = coefficient * oriented(basis)
            absolute = center + projected
            error = abs(projected - measured)
            rows.append({
                "id": target, "role": role, "true_azimuth_deg": azimuth, "altitude_deg": altitude,
                "measured_xy_px": [(center + measured).real, (center + measured).imag],
                "predicted_xy_px": [absolute.real, absolute.imag], "error_px": error,
            })
        maximum = {role: max(row["error_px"] for row in rows if row["role"] == role) for role in limits}
        return {
            "azimuth_sign": sign, "radial_scale_px": abs(coefficient),
            "north_image_bearing_deg": math.degrees(cmath.phase(coefficient)) % 360,
            "max_error_px": maximum, "targets": rows,
            "within_error_bounds": bool(coefficient) and all(maximum[role] <= limits[role] for role in limits),
        }

    candidates = [fit_direction(sign) for sign in (1, -1)]
    accepted = [candidate for candidate in candidates if candidate["within_error_bounds"]]
    return {
        "schema": "wanda.zenith-projection-trial/v1", "projection": code, "max_allowed_error_px": limits,
        "state": "checked" if len(accepted) == 1 else "ambiguous" if accepted else "outside_error_bounds",
        "selected_sign": accepted[0]["azimuth_sign"] if len(accepted) == 1 else None,
        "candidates": candidates,
    }


def measure_selection(root, selection):
    node = selected_id(selection.get("node_id"), "node")
    setup = selected_id(selection.get("optics_setup_id"), "optics setup")
    kind = selection.get("provenance")
    if kind not in ("physical", "simulated"):
        raise ValueError("Select physical or simulated provenance")
    assembly = selection.get("assembly")
    if assembly not in OPTICAL_ASSEMBLIES:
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
    frame_assembly = selected_optical_assembly(observation["provenance"])
    if frame_assembly is not None and frame_assembly != assembly:
        raise ValueError("The survey optical assembly differs from the selected calibration observation")
    pose = selection.get("fixed_pose_id")
    if pose is not None and selected_id(pose, "fixed camera pose") != observation["provenance"].get("fixed_pose_id"):
        raise ValueError("The fixed camera pose differs from the selected calibration observation")

    image = observation["image"]
    size = image["width_px"], image["height_px"]
    zenith = image_position(selection.get("zenith_xy"), *size, "the surveyed zenith")
    tolerance = selection.get("cross_ray_tolerance_px")
    if not finite_number(tolerance) or tolerance <= 0:
        raise ValueError("Select a positive cross_ray_tolerance_px")
    rays = selection.get("rays")
    if not isinstance(rays, list) or not all(isinstance(item, dict) for item in rays):
        raise ValueError("Select surveyed image rays")
    uncertainty = selection.get("altitude_uncertainty_deg")
    if uncertainty is not None and (not finite_number(uncertainty) or not 0 <= uncertainty < 90):
        raise ValueError("Select an altitude measurement uncertainty from 0° to below 90°")

    results = {}
    for item in rays:
        measurement = measure_ray(item, size, zenith, tolerance, uncertainty or 0)
        bearing = measurement["bearing_deg"]
        if bearing in results:
            raise ValueError(f"Ray bearing {bearing}° was selected more than once")
        results[bearing] = measurement
    if not AXIS_BEARINGS <= results.keys():
        raise ValueError("The field-of-view axes need 0°, 90°, 180° and 270° sightings")

    axes = {
        "horizontal": axis_bracket(results[0], results[180], uncertainty),
        "vertical": axis_bracket(results[90], results[270], uncertainty),
    }
    bound = "visible_span_deg" if uncertainty is None else "visible_span_lower_bound_deg"
    report = {
        "schema": "wanda.fixed-fov/v1", "node_id": node, "optics_setup_id": setup,
        "assembly": assembly, "survey_method": survey, "provenance": kind,
        "capture_id": observation["capture_id"], "manifest_sha256": digest, "image_sha256": image["sha256"],
        "image_size_px": size, "zenith_xy_px": zenith, "cross_ray_tolerance_px": tolerance,
        "axes": axes,
        "field_of_view": {
            "horizontal_deg": axes["horizontal"][bound],
            "vertical_deg": axes["vertical"][bound],
            "method": "Surveyed visible lower bounds along the horizontal and vertical image axes through zenith",
        },
        "horizon": horizon_summary(results),
        "rays": [results[key] for key in sorted(results)],
    }
    if uncertainty is not None:
        report["altitude_uncertainty_deg"] = uncertainty
        if min(report["field_of_view"][axis] for axis in ("horizontal_deg", "vertical_deg")) <= 0:
            raise ValueError("The altitude uncertainty leaves no positive field-of-view bound")
    if pose is not None:
        report["fixed_pose_id"] = pose
    if "projection_trial" in selection:
        trial = selection["projection_trial"]
        if not isinstance(trial, dict):
            raise ValueError("Select a projection trial object")
        report["projection_trial"] = fit_zenith_projection(trial, size, zenith)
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
    return 2 if report.get("projection_trial", {}).get("state") in ("ambiguous", "outside_error_bounds") else 0


if __name__ == "__main__":
    raise SystemExit(main())
