"""Review a restrained WANDA mount's powered static holding measurements."""

import argparse
from hashlib import sha256
import json
import math
from pathlib import Path

from mount.onstepx_evidence import numeric_axes
from mount.static_loads import angle_range, nonnegative
from mount.travel_limits import number
from utils.observation_files import read_archive_file


AXES = ("ra", "dec")
MAX_TRIAL_BYTES = 1024 * 1024


def select_reports(trial, travel_bytes, loads_bytes):
    travel, loads = map(json.loads, (travel_bytes, loads_bytes))
    travel_digest, load_digest = (sha256(raw).hexdigest() for raw in (travel_bytes, loads_bytes))
    kind, assembly = trial["provenance"], trial["assembly_id"]
    if (
        trial["schema"] != "wanda.mount-holding-trial/v1" or kind not in ("simulated", "measured")
        or any(not isinstance(trial[key], str) or not trial[key].strip()
               for key in ("assembly_id", "holding_configuration", "angle_measurement", "torque_measurement"))
    ):
        raise ValueError("Record the assembly, holding configuration, provenance and measurement methods")
    if (
        trial["travel_report_sha256"] != travel_digest or trial["static_load_report_sha256"] != load_digest
        or travel["schema"] != "wanda.mount-travel-screen/v1" or travel["continuous_clearance_pass"] is not True
        or not isinstance(travel["candidate_ranges_deg"], dict)
        or loads["schema"] != "wanda.mount-static-loads/v1" or loads["travel_report_sha256"] != travel_digest
        or loads["envelope_sha256"] != travel["envelope_sha256"]
        or loads.get("dec_axis_offset_yz_mm") != travel.get("dec_axis_offset_yz_mm")
        or any((item["assembly_id"], item["input_provenance"]) != (assembly, kind) for item in (travel, loads))
    ):
        raise ValueError("Select the exact travel and restricted load reports for the same assembly and provenance")
    ranges = {}
    for axis in AXES:
        key = f"{axis}_range_deg"
        lower, upper = angle_range(travel["candidate_ranges_deg"][key])
        if loads[key] != [lower, upper] or not lower < 0 < upper:
            raise ValueError("The load report must use the selected travel ranges")
        ranges[axis] = [lower, upper]
    return ranges, loads


def assess_axis(axis, test, target, ranges, proof_multiplier):
    error = nonnegative(test, "angle_uncertainty_deg")
    torque_error = nonnegative(test, "torque_uncertainty_nm")
    pose_limit = nonnegative(test, "peak_pose_tolerance_deg", positive=True)
    dwell_limit = nonnegative(test, "minimum_dwell_s", positive=True)
    max_gap = nonnegative(test, "max_sample_gap_s", positive=True)
    before = numeric_axes(test["before_deg"], AXES, "pre-load pose")
    released = numeric_axes(test["released_deg"], AXES, "settled pose after release")
    peak = numeric_axes(target["nominal_peak_pose_deg"], AXES, "modeled peak load pose")

    dwell = test["dwell"]
    if not isinstance(dwell, list) or len(dwell) < 2 or not all(isinstance(sample, dict) for sample in dwell):
        raise ValueError("Record at least two loaded samples spanning the dwell")
    times = [nonnegative(sample, "elapsed_s") for sample in dwell]
    gaps = [end - start for start, end in zip(times, times[1:])]
    if times[0] != 0 or min(gaps) <= 0:
        raise ValueError("Start the loaded samples at zero and order them by increasing elapsed time")
    torque = [number(sample, "net_torque_nm") for sample in dwell]
    loaded = [numeric_axes(sample["pose_deg"], AXES, "loaded mechanical pose") for sample in dwell]
    pose_error = max(abs(pose[name] - peak[name]) for pose in (before, *loaded) for name in AXES) + error
    nominal = number(target, "nominal_peak_gravity_torque_signed_nm")
    direction = math.copysign(1, nominal or torque[0] or 1)
    required_torque = proof_multiplier * nonnegative(target, "static_torque_upper_bound_nm")
    torque_lower = min(direction * value for value in torque) - torque_error
    angles = [pose[axis] for pose in loaded]
    deflection = max(abs(value - before[axis]) for value in angles) + 2 * error
    creep = max(angles) - min(angles) + 2 * error
    residual = abs(released[axis] - before[axis]) + 2 * error

    checks = {
        "powered_hold_on_selected_load_path": test["powered_hold_unassisted_verified"],
        "settled_after_unloading": test["release_settled_verified"],
    }
    if any(type(value) is not bool for value in checks.values()):
        raise ValueError("Record bench verification of powered holding and settling after unloading")
    checks.update(
        near_peak_pose=pose_error <= pose_limit,
        poses_inside_travel=all(
            ranges[name][0] + error <= pose[name] <= ranges[name][1] - error
            for pose in (before, *loaded, released) for name in AXES
        ),
        dwell_duration=times[-1] >= dwell_limit,
        sample_spacing=max(gaps) <= max_gap,
        proof_load=torque_lower > 0 and torque_lower >= required_torque,
        deflection=deflection <= nonnegative(test, "max_deflection_deg", positive=True),
        creep=creep <= nonnegative(test, "max_creep_deg", positive=True),
        residual=residual <= nonnegative(test, "max_residual_deg", positive=True),
    )
    return {
        "modeled_peak_pose_deg": peak, "before_deg": before, "released_deg": released,
        "peak_pose_error_upper_deg": pose_error, "loaded_sample_count": len(dwell),
        "dwell_s": times[-1], "observed_max_sample_gap_s": max(gaps), "torque_direction": int(direction),
        "required_net_torque_nm": required_torque, "net_torque_lower_nm": torque_lower,
        "holding_margin_lower_nm": torque_lower - required_torque, "deflection_upper_deg": deflection,
        "creep_upper_deg": creep, "residual_upper_deg": residual, "checks": checks,
    }


def holding_report(trial_bytes, travel_bytes, loads_bytes):
    trial = json.loads(trial_bytes)
    ranges, loads = select_reports(trial, travel_bytes, loads_bytes)
    proof = number(trial, "proof_multiplier", minimum=1)
    axes = {axis: assess_axis(axis, trial["axes"][axis], loads[axis], ranges, proof) for axis in AXES}
    return {
        "schema": "wanda.mount-holding-report/v1", "input_provenance": trial["provenance"],
        "assembly_id": trial["assembly_id"], "holding_configuration": trial["holding_configuration"],
        "angle_measurement": trial["angle_measurement"], "torque_measurement": trial["torque_measurement"],
        "travel_report_sha256": trial["travel_report_sha256"],
        "static_load_report_sha256": trial["static_load_report_sha256"],
        "holding_trial_sha256": sha256(trial_bytes).hexdigest(), "proof_multiplier": proof, "axes": axes,
        "holding_trial_pass": all(all(axis["checks"].values()) for axis in axes.values()),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path, help="Private recorded holding trial")
    parser.add_argument("travel_report", type=Path, help="Selected travel report")
    parser.add_argument("static_load_report", type=Path, help="Selected restricted load report")
    args = parser.parse_args()
    try:
        report = holding_report(*(read_archive_file(path.resolve(strict=True), MAX_TRIAL_BYTES) for path in (
            args.trial, args.travel_report, args.static_load_report,
        )))
        output = json.dumps(report, indent=2, allow_nan=False)
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as error:
        parser.exit(1, f"{error}\n")
    print(output)
    return 0 if report["holding_trial_pass"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
