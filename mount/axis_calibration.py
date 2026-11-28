"""Map stationary OnStepX instrument angles to measured home-relative axes."""

import argparse
from hashlib import sha256
import json
import math
from pathlib import Path

from dev_tools.probe_onstepx import FIRMWARE_REFERENCE, stationary_gem_status
from mount.equatorial_bench import finite_number
from mount.onstepx_evidence import (
    MAX_EVIDENCE_BYTES, configuration_identity, instrument_angles, numeric_axes,
    pinned_file, readback, readback_started, utc_time,
)
from utils.observation import manifest_bytes
from utils.observation_files import read_archive_file


SIDES = ("east", "west")
AXES = (("ra", "axis1"), ("dec", "axis2"))


def wrapped_delta(angle):
    return (angle + 180) % 360 - 180


def read_sample(root, item, kind, binding=None):
    raw = pinned_file(root, item["readback"], item["sha256"])
    result = json.loads(raw)
    axes, mount = result["instrument_axes"], result["mount"]
    status = mount["status_reply"]
    side = mount["pier_side"]
    if (
        result["schema"] != "wanda.onstepx-readback/v1" or result["protocol_reference"] != FIRMWARE_REFERENCE
        or result["provenance"] != ("simulated" if kind == "simulated" else "controller-reported")
        or mount["geometry"] != "gem" or side not in SIDES
        or not isinstance(status, str) or not stationary_gem_status(status, pier_side=side)
        or axes["stationary_bracket"] is not True
    ):
        raise ValueError("Select a stationary GEM readback with a known pier side and matching provenance")
    firmware = result["firmware"]
    if firmware["product"] != "On-Step" or not all(
        isinstance(firmware.get(key), str) and firmware[key].strip() for key in ("version", "pinmap")
    ):
        raise ValueError("The readback needs the selected OnStepX identity")
    if item["role"] not in ("fit", "check"):
        raise ValueError("Select a fit or independent check role for each sample")
    if binding is not None:
        moment, configuration = readback(raw, "simulated" if kind == "simulated" else "controller-reported")
        if readback_started(result, moment) <= utc_time(binding["baseline_at_utc"]):
            raise ValueError("Capture the calibration readbacks after the selected configuration baseline")
        if configuration_identity(configuration) != binding["controller_configuration_sha256"]:
            raise ValueError("A calibration readback differs from the selected controller configuration")
    return {
        "sha256": item["sha256"], "firmware": firmware, "side": side, "role": item["role"],
        "instrument": instrument_angles(axes["angles_deg"]),
        "mechanical": numeric_axes(item["mechanical_deg"], ("ra", "dec"), "independent mechanical angles"),
    }


def selected_configuration(root, reference, travel_sha, kind, assembly):
    config_report = json.loads(pinned_file(root, reference["report"], reference["report_sha256"]))
    current = reference["current_readback"]
    if (
        config_report["schema"] != "wanda.onstepx-configuration-comparison/v1"
        or config_report["input_provenance"] != kind or config_report["assembly_id"] != assembly
        or config_report["travel_report_sha256"] != travel_sha or config_report["configuration_match"] is not True
        or config_report["changed_settings"] != {} or config_report["current_readback_sha256"] != current["sha256"]
    ):
        raise ValueError("Select the matching configuration comparison and its exact current readback")
    raw = pinned_file(root, current["readback"], current["sha256"])
    moment, configuration = readback(raw, "simulated" if kind == "simulated" else "controller-reported")
    if moment != utc_time(config_report["read_at_utc"]):
        raise ValueError("The current configuration readback time differs from the selected baseline")
    return {
        "configuration_report_sha256": reference["report_sha256"],
        "baseline_readback_sha256": current["sha256"], "baseline_at_utc": moment.isoformat(),
        "controller_configuration_sha256": configuration_identity(configuration),
        "flip_home_mode": configuration["settings"]["flip_home_mode"],
    }


def fit_axis(fit, checks, axis, instrument, tolerance):
    lower = min(point["mechanical"][axis] for point in fit)
    upper = max(point["mechanical"][axis] for point in fit)
    if upper == lower or upper - lower >= 360:
        raise ValueError(f"The fit for {axis} needs an observed span within one mechanical turn")

    fits = []
    for sign in (-1, 1):
        offsets = [point["mechanical"][axis] - sign * point["instrument"][instrument] for point in fit]
        anchor = offsets[0]
        offsets = [anchor + wrapped_delta(offset - anchor) for offset in offsets]
        offset = wrapped_delta((min(offsets) + max(offsets)) / 2)
        residual = max(abs(wrapped_delta(candidate - offset)) for candidate in offsets)
        if residual <= tolerance:
            fits.append((sign, offset, residual))
    if len(fits) != 1:
        raise ValueError(f"The {axis} direction and offset were inconsistent or ambiguous")
    sign, offset, residual = fits[0]
    for point in checks:
        if not lower <= point["mechanical"][axis] <= upper:
            raise ValueError(f"Independent {axis} checks must fall inside the fitted span")
    max_check = max(
        abs(wrapped_delta(point["mechanical"][axis] - sign * point["instrument"][instrument] - offset))
        for point in checks
    )
    if max_check > tolerance:
        raise ValueError(f"Independent {axis} checks exceeded the selected residual limit")
    return {
        "instrument_axis": instrument, "sign": sign, "offset_deg_modulo_360": offset,
        "fit_span_deg": [lower, upper], "max_fit_residual_deg": residual, "max_check_residual_deg": max_check,
    }


def target_axis(mapping, angle, travel, margin):
    lower = max(travel[0], mapping["fit_span_deg"][0]) + margin
    upper = min(travel[1], mapping["fit_span_deg"][1]) - margin
    base = mapping["sign"] * angle + mapping["offset_deg_modulo_360"]
    branches = range(math.ceil((lower - base) / 360), math.floor((upper - base) / 360) + 1)
    return base + 360 * branches.start if len(branches) == 1 else None


def calibrate(root, selection, travel_bytes):
    travel_sha = sha256(travel_bytes).hexdigest()
    travel = json.loads(travel_bytes)
    kind, assembly = selection["provenance"], selection["assembly_id"]
    if (
        kind not in ("simulated", "measured") or not isinstance(assembly, str) or not assembly.strip()
        or travel_sha != selection["travel_report_sha256"] or travel["schema"] != "wanda.mount-travel-screen/v1"
        or travel["input_provenance"] != kind or travel["assembly_id"] != assembly
        or travel["continuous_clearance_pass"] is not True or not isinstance(travel["candidate_ranges_deg"], dict)
    ):
        raise ValueError("Select a matching travel report with candidate ranges for this assembly and provenance")
    bounds = {}
    for axis, _ in AXES:
        pair = travel["candidate_ranges_deg"][f"{axis}_range_deg"]
        if not isinstance(pair, list) or len(pair) != 2 or not all(map(finite_number, pair)) or not -360 <= pair[0] < 0 < pair[1] <= 360:
            raise ValueError("The travel report contains invalid mechanical ranges")
        bounds[axis] = pair

    tolerance = numeric_axes(selection["max_residual_deg"], ("ra", "dec"), "residual limits")
    error = numeric_axes(selection["measurement_uncertainty_deg"], ("ra", "dec"), "measurement uncertainties")
    if any(not 0 <= error[axis] < tolerance[axis] < 180 for axis, _ in AXES):
        raise ValueError("Each residual limit must exceed its measurement uncertainty")
    sides = selection["pier_sides"]
    if not isinstance(sides, list) or not sides or any(side not in SIDES for side in sides) or len(set(sides)) != len(sides):
        raise ValueError("Select the allowed, distinct pier sides")

    selected = selection["samples"]
    if not isinstance(selected, list) or not selected:
        raise ValueError("Select a nonempty array of controller readbacks")
    reference = selection.get("configuration")
    binding = selected_configuration(root, reference, travel_sha, kind, assembly) if reference is not None else None
    samples = [read_sample(root, item, kind, binding) for item in selected]
    if len({point["sha256"] for point in samples}) != len(samples):
        raise ValueError("Select distinct controller readbacks")
    firmware = samples[0]["firmware"]
    for point in samples:
        if point["firmware"] != firmware or point["side"] not in sides:
            raise ValueError("Samples must use the same reported firmware and an allowed pier side")
        if any(not bounds[axis][0] + error[axis] <= point["mechanical"][axis] <= bounds[axis][1] - error[axis] for axis, _ in AXES):
            raise ValueError("An independent mechanical measurement is outside the candidate travel range")

    models = {}
    for side in sides:
        side_samples = [point for point in samples if point["side"] == side]
        fit = [point for point in side_samples if point["role"] == "fit"]
        checks = [point for point in side_samples if point["role"] == "check"]
        if len(fit) < 2 or not checks:
            raise ValueError(f"Pier side {side} needs fit points and an independent check")
        if any(check["mechanical"] == point["mechanical"] for check in checks for point in fit):
            raise ValueError("Independent checks must use different mechanical poses")
        models[side] = {axis: fit_axis(fit, checks, axis, instrument, tolerance[axis]) for axis, instrument in AXES}

    report = {
        "schema": "wanda.mount-axis-calibration/v1", "input_provenance": kind, "assembly_id": assembly,
        "travel_report_sha256": travel_sha, "firmware": firmware, "models": models,
        "max_residual_deg": tolerance, "measurement_uncertainty_deg": error,
        "readback_sha256": [point["sha256"] for point in samples], "candidate_mechanical_deg": None,
    }
    if binding is not None:
        report["configuration_binding"] = binding
    target = selection.get("target")
    if target is not None:
        side = target["pier_side"]
        if side not in models:
            raise ValueError("Select a calibrated pier side for the candidate")
        angles = instrument_angles(target["instrument_deg"])
        candidate = {
            axis: target_axis(models[side][axis], wrapped_delta(angles[instrument]), bounds[axis], tolerance[axis] + error[axis])
            for axis, instrument in AXES
        }
        report["target"] = {"pier_side": side, "instrument_deg": angles}
        if all(value is not None for value in candidate.values()):
            report["candidate_mechanical_deg"] = candidate
        else:
            report["unresolved_target_axes"] = [axis for axis, value in candidate.items() if value is None]
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("selection", type=Path)
    parser.add_argument("travel_report", type=Path)
    args = parser.parse_args()
    try:
        path = args.selection.resolve(strict=True)
        raw = read_archive_file(path, MAX_EVIDENCE_BYTES)
        travel = read_archive_file(args.travel_report.resolve(strict=True), MAX_EVIDENCE_BYTES)
        result = calibrate(path.parent, json.loads(raw), travel)
        result["selection_sha256"] = sha256(raw).hexdigest()
        output = manifest_bytes(result).decode()
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as error:
        parser.exit(1, f"{error}\n")
    print(output, end="")
    return 2 if "unresolved_target_axes" in result else 0


if __name__ == "__main__":
    raise SystemExit(main())
