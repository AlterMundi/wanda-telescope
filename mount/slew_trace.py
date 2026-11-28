"""Check an independently recorded WANDA slew against its qualified bench range."""

import argparse
from hashlib import sha256
from itertools import pairwise
import json
import math
from pathlib import Path

from mount.axis_calibration import SIDES, numeric_axes
from mount.equatorial_bench import finite_number
from utils.observation import manifest_bytes
from utils.observation_files import read_archive_file


AXES = ("ra", "dec")
MAX_TRACE_BYTES = 4 * 1024 * 1024


def selected_reports(trial, travel_bytes, calibration_bytes):
    travel = json.loads(travel_bytes)
    calibration = json.loads(calibration_bytes)
    travel_hash = sha256(travel_bytes).hexdigest()
    if (
        trial["schema"] != "wanda.mount-slew-trial/v1" or trial["provenance"] not in ("simulated", "measured")
        or not isinstance(trial["assembly_id"], str) or not trial["assembly_id"].strip()
        or travel["schema"] != "wanda.mount-travel-screen/v1" or travel["continuous_clearance_pass"] is not True
        or not isinstance(travel["candidate_ranges_deg"], dict)
        or calibration["schema"] != "wanda.mount-axis-calibration/v1" or calibration["travel_report_sha256"] != travel_hash
        or trial["axis_report_sha256"] != sha256(calibration_bytes).hexdigest()
        or any(report["input_provenance"] != trial["provenance"] or report["assembly_id"] != trial["assembly_id"]
               for report in (travel, calibration))
    ):
        raise ValueError("Select matching calibration and travel reports for the trial assembly and provenance")
    target = numeric_axes(calibration["candidate_mechanical_deg"], AXES, "calibrated destination")
    side = calibration["target"]["pier_side"]
    if side not in SIDES or side not in calibration["models"]:
        raise ValueError("Select a resolved destination on a calibrated pier side")
    return travel, calibration, target, side


def read_samples(trial, time_error):
    records = trial["samples"]
    if not isinstance(records, list) or len(records) < 2:
        raise ValueError("Record the motion from the initial through the final axis positions")
    samples = []
    for record in records:
        when = record["elapsed_s"]
        if (not finite_number(when) or (not samples and when != 0)
                or (samples and when - samples[-1][0] <= 2 * time_error)):
            raise ValueError("Timestamps must start at zero and increase beyond their uncertainty")
        positions = numeric_axes(record["mechanical_deg"], AXES, "measured positions")
        if any(abs(value) > 360 for value in positions.values()):
            raise ValueError("Record home-relative positions without wrapping the mechanical angles")
        samples.append((when, positions))
    return samples


def axis_path(samples, axis, travel, *, rate, angle_error, time_error):
    operating = travel["axes"][axis]["operating_speed_deg_s"]
    ends = travel["candidate_ranges_deg"][f"{axis}_range_deg"]
    if (not finite_number(operating) or not 0 < rate <= operating or not isinstance(ends, list)
            or len(ends) != 2 or not all(map(finite_number, ends)) or not -360 <= ends[0] < 0 < ends[1] <= 360):
        raise ValueError(f"Use the qualified {axis} travel and an independently established speed cap within its operating rate")

    lower, upper = math.inf, -math.inf
    outside, inconsistent = [], []
    for index, ((t0, start), (t1, finish)) in enumerate(pairwise(samples)):
        reach = rate * (t1 - t0 + 2 * time_error)
        if not math.isfinite(reach):
            raise ValueError("Elapsed times and speed caps must give finite angular bounds")
        p0, p1 = start[axis], finish[axis]
        if abs(p1 - p0) > reach + 2 * angle_error:
            inconsistent.append(index)
            continue
        # Each axis angle is bounded by both endpoints and the speed cap.
        # The average of the two endpoint inequalities removes unknown time.
        center = (p0 + p1) / 2
        radius = reach / 2 + angle_error
        lower, upper = min(lower, center - radius), max(upper, center + radius)
        if center - radius < ends[0] or center + radius > ends[1]:
            outside.append(index)
    return {
        "candidate_range_deg": ends, "speed_cap_deg_s": rate,
        "observed_path_bound_deg": None if inconsistent else [lower, upper],
        "inconsistent_intervals": inconsistent, "outside_or_unresolved_intervals": outside,
        "samples_definitely_outside": [index for index, (_, pos) in enumerate(samples)
                                       if pos[axis] + angle_error < ends[0] or pos[axis] - angle_error > ends[1]],
    }


def pose_check(sample, expected, uncertainty, tolerance):
    errors = {axis: abs(sample[axis] - expected[axis]) + uncertainty[axis] for axis in AXES}
    return {"error_bound_deg": errors, "within_tolerance": all(errors[axis] <= tolerance[axis] for axis in AXES)}


def screen_slew(trial, travel_bytes, calibration_bytes):
    travel, calibration, destination, side = selected_reports(trial, travel_bytes, calibration_bytes)
    for key in ("angle_measurement", "speed_cap_source"):
        if not isinstance(trial[key], str) or not trial[key].strip():
            raise ValueError(f"Record the independent {key}")
    time_error = trial["time_uncertainty_s"]
    angle_error = numeric_axes(trial["angle_uncertainty_deg"], AXES, "angle uncertainty")
    rate = numeric_axes(trial["speed_cap_deg_s"], AXES, "speed caps")
    tolerance = numeric_axes(trial["pose_tolerance_deg"], AXES, "pose tolerance")
    if (not finite_number(time_error) or time_error < 0
            or any(not 0 <= angle_error[axis] < tolerance[axis] <= 360 for axis in AXES)):
        raise ValueError("Select finite timing uncertainty and pose tolerances exceeding the angle uncertainties")
    samples = read_samples(trial, time_error)
    axes = {
        axis: axis_path(samples, axis, travel, rate=rate[axis], angle_error=angle_error[axis], time_error=time_error)
        for axis in AXES
    }

    checks, previous_index = [], 0
    labels = set()
    waypoints = trial.get("waypoints", [])
    if not isinstance(waypoints, list):
        raise ValueError("Select an array of intermediate waypoint checks")
    for waypoint in waypoints:
        name, index = waypoint["label"], waypoint["sample_index"]
        if (not isinstance(name, str) or not name.strip() or name in labels or type(index) is not int
                or not previous_index < index < len(samples) - 1):
            raise ValueError("Select distinct intermediate waypoints in sample order")
        expected = numeric_axes(waypoint["mechanical_deg"], AXES, "expected waypoint")
        if any(abs(value) > 360 for value in expected.values()):
            raise ValueError("Expected waypoints must use home-relative mechanical angles")
        checks.append({"label": name, "sample_index": index, **pose_check(samples[index][1], expected, angle_error, tolerance)})
        labels.add(name)
        previous_index = index

    calibration_error = numeric_axes(calibration["max_residual_deg"], AXES, "calibration residual limits")
    calibration_measurement = numeric_axes(calibration["measurement_uncertainty_deg"], AXES, "calibration uncertainty")
    if any(not 0 <= calibration_measurement[axis] < calibration_error[axis] < 180 for axis in AXES):
        raise ValueError("The selected calibration needs valid uncertainty bounds")
    destination_uncertainty = {
        axis: angle_error[axis] + calibration_error[axis] + calibration_measurement[axis] for axis in AXES
    }
    end = pose_check(samples[-1][1], destination, destination_uncertainty, tolerance)
    start_side = trial["start_pier_side"]
    finish = trial["finish"]
    if (start_side not in SIDES or start_side not in calibration["models"]
            or finish["state"] not in ("settled", "aborted", "fault") or finish["pier_side"] not in (None, *SIDES)):
        raise ValueError("Record the calibrated starting pier side and the observed final state and pier side")
    path_pass = all(not item["inconsistent_intervals"] and not item["outside_or_unresolved_intervals"] for item in axes.values())
    positions = {axis: [pose[axis] for _, pose in samples] for axis in AXES}
    moved = any(max(values) - min(values) > 2 * angle_error[axis] for axis, values in positions.items())
    return {
        "schema": "wanda.mount-slew-screen/v1", "input_provenance": trial["provenance"], "assembly_id": trial["assembly_id"],
        "travel_report_sha256": calibration["travel_report_sha256"], "axis_report_sha256": trial["axis_report_sha256"],
        "sample_count": len(samples), "duration_s": samples[-1][0], "axes": axes, "waypoints": checks,
        "start_pier_side": start_side,
        "finish": {"observed": finish, "expected_pier_side": side, **end}, "motion_observed": moved,
        "path_within_range": path_pass,
        "slew_trial_pass": (path_pass and moved and end["within_tolerance"]
                            and finish["state"] == "settled" and finish["pier_side"] == side
                            and all(check["within_tolerance"] for check in checks)),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    parser.add_argument("travel_report", type=Path)
    parser.add_argument("axis_report", type=Path)
    args = parser.parse_args()
    try:
        raw, travel, axes = (
            read_archive_file(path.resolve(strict=True), MAX_TRACE_BYTES)
            for path in (args.trial, args.travel_report, args.axis_report)
        )
        report = screen_slew(json.loads(raw), travel, axes)
        report["trial_sha256"] = sha256(raw).hexdigest()
        output = manifest_bytes(report).decode()
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as error:
        parser.exit(1, f"{error}\n")
    print(output, end="")
    return 0 if report["slew_trial_pass"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
