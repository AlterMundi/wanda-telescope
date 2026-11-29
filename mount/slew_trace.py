"""Check an independently recorded WANDA slew against its qualified bench range."""

import argparse
from datetime import timedelta
from hashlib import sha256
from itertools import pairwise
import json
import math
from pathlib import Path

from dev_tools.probe_onstepx import stationary_gem_status
from mount.axis_calibration import SIDES, target_axis, wrapped_delta
from mount.equatorial_bench import finite_number
from mount.onstepx_evidence import configuration_identity, numeric_axes, pinned_file, readback, readback_started, utc_time
from mount.travel_limits import WATCHDOG_EVENTS, trace_settings
from utils.observation import manifest_bytes
from utils.observation_files import read_archive_file


AXES = ("ra", "dec")
MAX_TRACE_BYTES = 4 * 1024 * 1024
INTERRUPTION_EVENTS = ("command_stop", "power_cut", *WATCHDOG_EVENTS)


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
    if trial["provenance"] == "measured":
        trace_settings(travel.get("trace_bounds"))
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


def check_configuration_bracket(root, trial, travel, calibration, samples, *, time_error, uncertainty, tolerance):
    binding = calibration.get("configuration_binding")
    evidence = trial.get("configuration_readbacks")
    if binding is None:
        if evidence is not None:
            raise ValueError("Select a configuration-bound axis calibration for these slew readbacks")
        return None
    if root is None or not isinstance(evidence, dict) or set(evidence) != {"before", "after"}:
        raise ValueError("Select the stationary controller readbacks before and after this slew")
    provenance = "simulated" if trial["provenance"] == "simulated" else "controller-reported"
    times, positions = {}, {}
    for label, index, side in (("before", 0, trial["start_pier_side"]), ("after", -1, trial["finish"]["pier_side"])):
        item = evidence[label]
        raw = pinned_file(root, item["readback"], item["sha256"])
        now, configuration = readback(raw, provenance)
        if configuration_identity(configuration) != binding["controller_configuration_sha256"]:
            raise ValueError(f"The {label} slew readback differs from the calibrated controller configuration")
        reading = json.loads(raw)
        status = reading["mount"]["status_reply"]
        if not stationary_gem_status(status, pier_side=side):
            raise ValueError(f"The {label} slew readback does not confirm the recorded pier side")
        times[label] = readback_started(reading, now), now
        if side in calibration["models"]:
            models = calibration["models"][side]
            angles = reading["instrument_axes"]["angles_deg"]
            expected = {
                axis: target_axis(models[axis], wrapped_delta(angles[models[axis]["instrument_axis"]]),
                                  travel["candidate_ranges_deg"][axis + "_range_deg"], uncertainty[axis])
                for axis in AXES
            }
            if any(expected[axis] is None for axis in AXES):
                raise ValueError(f"The {label} readback does not resolve inside the calibrated mechanical range")
            positions[label] = pose_check(samples[index][1], expected, uncertainty, tolerance)
    started = utc_time(trial["started_at_utc"])
    ended = started + timedelta(seconds=samples[-1][0])
    if not (
        utc_time(binding["baseline_at_utc"]) <= times["before"][0]
        and times["before"][1] < started - timedelta(seconds=time_error)
        and times["after"][0] > ended + timedelta(seconds=time_error)
    ):
        raise ValueError("The controller readbacks must bracket the complete slew and its time uncertainty")
    return {
        "controller_configuration_sha256": binding["controller_configuration_sha256"],
        "configuration_report_sha256": binding["configuration_report_sha256"],
        "before_sha256": evidence["before"]["sha256"], "after_sha256": evidence["after"]["sha256"],
        "readback_intervals_utc": {label: [time.isoformat() for time in interval] for label, interval in times.items()},
        "started_at_utc": started.isoformat(), "ended_at_utc": ended.isoformat(),
        "endpoint_checks": positions,
        "endpoints_match": all(endpoint["within_tolerance"] for endpoint in positions.values()),
    }


def axis_path(samples, axis, travel, *, rate, angle_error, time_error, stop_limits=None):
    operating = travel["axes"][axis]["operating_speed_deg_s"]
    ends = travel["candidate_ranges_deg"][f"{axis}_range_deg"] if stop_limits is None else stop_limits
    if (not finite_number(operating) or operating <= 0 or not finite_number(rate) or rate <= 0
            or (stop_limits is None and rate > operating) or not isinstance(ends, list)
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


def watchdog_inhibit_readback(record, trigger, rest, time_error):
    if not isinstance(record, dict) or set(record) != {"elapsed_s", "time_uncertainty_s", "verified", "measurement"}:
        raise ValueError("Record the independent drive inhibit, its time uncertainty and measurement method")
    when, uncertainty = record["elapsed_s"], record["time_uncertainty_s"]
    if (
        type(record["verified"]) is not bool or (record["verified"] and when is None)
        or not finite_number(uncertainty) or uncertainty < 0
        or not isinstance(record["measurement"], str) or not record["measurement"].strip()
        or (when is not None and (not finite_number(when) or not trigger <= when <= rest))
    ):
        raise ValueError("Use the independent inhibit time on the shared fault-to-rest clock")
    if when is None:
        return {**record, "seconds_to_inhibit_upper_s": None, "ordered_between_fault_and_rest": False}
    error = uncertainty + time_error
    bound = when - trigger + error
    if not finite_number(bound):
        raise ValueError("The fault-to-inhibit time bound must remain finite")
    return {**record, "seconds_to_inhibit_upper_s": bound,
            "ordered_between_fault_and_rest": when - trigger >= error and rest - when >= error}


def trigger_speed_readback(record, caps):
    if not isinstance(record, dict) or set(record) != {"deg_s", "uncertainty_deg_s", "measurement"}:
        raise ValueError("Record both independent speed measurements at the trigger and their uncertainty")
    speed = numeric_axes(record["deg_s"], AXES, "trigger speed")
    uncertainty = numeric_axes(record["uncertainty_deg_s"], AXES, "trigger speed uncertainty")
    if min(uncertainty.values()) < 0 or not isinstance(record["measurement"], str) or not record["measurement"].strip():
        raise ValueError("Select a trigger speed measurement method and nonnegative uncertainty")
    lower = {axis: max(0, abs(speed[axis]) - uncertainty[axis]) for axis in AXES}
    if any(lower[axis] > caps[axis] for axis in AXES):
        raise ValueError("The measured trigger speed exceeds the selected approach cap")
    return {**record, "absolute_lower_deg_s": lower}


def interruption_report(trial, samples, travel, *, rate, angle_error, time_error):
    stop = trial["interruption"]
    event = stop.get("event") if isinstance(stop, dict) else None
    watchdog_event = event in WATCHDOG_EVENTS
    fields = {"event", "trigger_sample_index", "rest_verified", "speed_cap_deg_s", "speed_cap_source"}
    if watchdog_event:
        fields.add("watchdog_inhibit")
    if not isinstance(stop, dict) or set(stop) - {"trigger_speed"} != fields:
        raise ValueError("Record the interrupted slew's event, trigger sample, independent rest and stop speed bounds")
    trigger = stop["trigger_sample_index"]
    if (
        event not in INTERRUPTION_EVENTS or trial["finish"]["state"] not in ("aborted", "fault")
        or type(trigger) is not int or not 0 < trigger < len(samples) - 1 or type(stop["rest_verified"]) is not bool
        or not isinstance(stop["speed_cap_source"], str) or not stop["speed_cap_source"].strip()
    ):
        raise ValueError("Select an interrupted slew with samples before the trigger and through rest")
    stop_rates = numeric_axes(stop["speed_cap_deg_s"], AXES, "independent stop speed bounds")
    trigger_speed = trigger_speed_readback(stop["trigger_speed"], rate) if "trigger_speed" in stop else None
    trigger_at, rest_at = samples[trigger][0], samples[-1][0]
    elapsed = rest_at - trigger_at + 2 * time_error
    inhibit = None
    watchdog = travel.get("watchdog")
    if watchdog_event:
        if not isinstance(watchdog, dict) or watchdog.get("screen_pass") is not True:
            raise ValueError("Select passing watchdog travel evidence for the interrupted slew")
        inhibit = watchdog_inhibit_readback(stop["watchdog_inhibit"], trigger_at, rest_at, time_error)
    trace = travel.get("trace_bounds")
    stop_clock_error = trace_settings(trace)["interval_uncertainty_s"] if trace is not None else 0
    axes = {}
    for axis in AXES:
        bench = travel["axes"][axis]
        sides = [bench[side] for side in ("negative", "positive")]
        events = [side["events"].get(event) for side in sides]
        if any(item is None for item in events):
            raise ValueError(f"The selected {axis} travel does not include the interruption event")
        reserve = bench["reserve_deg"]
        outer = [side["outer_boundary_along_deg"] for side in sides]
        if not finite_number(reserve) or reserve <= 0 or not all(finite_number(edge) and reserve < edge <= 360 for edge in outer):
            raise ValueError(f"Select the physical stop bounds and positive reserve for {axis}")
        limits = [-outer[0] + reserve, outer[1] - reserve]
        budgets = [item["max_excursion_bound_deg"] for item in events]
        durations = [item["max_seconds_to_rest"] for item in events]
        if watchdog_event:
            if any(item.get("independent_inhibit_verified") is not True for item in events):
                raise ValueError(f"The selected {axis} watchdog stop reports must verify independent drive inhibit")
            durations = [watchdog["max_rest_delay_s"], *(item["max_fault_to_rest_upper_s"] for item in events)]
        rest_error = 0 if watchdog_event else stop_clock_error
        if not all(finite_number(value) and value >= 0 for value in (*budgets, *durations)):
            raise ValueError(f"The selected {axis} event must give finite nonnegative travel and rest bounds")
        before = axis_path(samples[:trigger + 1], axis, travel, rate=rate[axis], angle_error=angle_error[axis], time_error=time_error)
        candidate = before["candidate_range_deg"]
        if candidate[0] < limits[0] or candidate[1] > limits[1]:
            raise ValueError(f"The selected {axis} operating range exceeds its reserved stop limits")
        after = axis_path(samples[trigger:], axis, travel, rate=stop_rates[axis], angle_error=angle_error[axis],
                          time_error=time_error, stop_limits=limits)
        position = samples[trigger][1][axis]
        movement = abs(position - samples[trigger - 1][1][axis]) > 2 * angle_error[axis]
        path = after["observed_path_bound_deg"]
        excursion = None if path is None else max(abs(stop_position - position) for stop_position in path) + angle_error[axis]
        axes[axis] = {
            "motion_seen_before_trigger": movement,
            "before_trigger_within_operating_range": not before["inconsistent_intervals"] and not before["outside_or_unresolved_intervals"],
            "stop_within_reserved_geometry": not after["inconsistent_intervals"] and not after["outside_or_unresolved_intervals"],
            "stop_path_bound_deg": path, "stop_limits_deg": limits,
            "stop_excursion_upper_deg": excursion, "bench_excursion_bound_deg": min(budgets),
            "bench_rest_bound_s": min(durations) + rest_error,
            "excursion_within_bench_bound": excursion is not None and excursion <= min(budgets),
            "rest_within_bench_bound": elapsed <= min(durations) + rest_error,
        }
        if inhibit is not None:
            limits_s = [watchdog["max_inhibit_delay_s"], *(item["max_fault_to_inhibit_upper_s"] for item in events)]
            if not all(finite_number(value) and value >= 0 for value in limits_s):
                raise ValueError(f"The selected {axis} watchdog stop reports must give known inhibit time bounds")
            measured = inhibit["seconds_to_inhibit_upper_s"]
            axes[axis].update(bench_inhibit_bound_s=min(limits_s),
                              inhibit_within_bench_bound=measured is not None and measured <= min(limits_s))
    checks = {key: all(axis[key] for axis in axes.values()) for key in (
        "motion_seen_before_trigger", "before_trigger_within_operating_range", "stop_within_reserved_geometry",
        "excursion_within_bench_bound", "rest_within_bench_bound",
    )}
    if inhibit is not None:
        checks.update(
            independent_inhibit_verified=inhibit["verified"],
            inhibit_order_verified=inhibit["ordered_between_fault_and_rest"],
            inhibit_within_bench_bound=all(axis["inhibit_within_bench_bound"] for axis in axes.values()),
        )
    return {
        "event": event, "trigger_sample_index": trigger, "rest_verified": stop["rest_verified"],
        "stop_speed_cap_deg_s": stop_rates, "stop_speed_cap_source": stop["speed_cap_source"],
        "seconds_to_rest_upper_s": elapsed, "axes": axes, "checks": checks,
        "stop_trial_pass": stop["rest_verified"] and all(checks.values()),
        **({"watchdog_inhibit": inhibit} if inhibit is not None else {}),
        **({"trigger_speed": trigger_speed} if trigger_speed is not None else {}),
    }


def pose_check(sample, expected, uncertainty, tolerance):
    errors = {axis: abs(sample[axis] - expected[axis]) + uncertainty[axis] for axis in AXES}
    return {"error_bound_deg": errors, "within_tolerance": all(errors[axis] <= tolerance[axis] for axis in AXES)}


def screen_slew(trial, travel_bytes, calibration_bytes, *, root=None):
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
    configuration = check_configuration_bracket(root, trial, travel, calibration, samples, time_error=time_error,
                                                uncertainty=destination_uncertainty, tolerance=tolerance)
    report = {
        "schema": "wanda.mount-slew-screen/v1", "input_provenance": trial["provenance"], "assembly_id": trial["assembly_id"],
        "travel_report_sha256": calibration["travel_report_sha256"], "axis_report_sha256": trial["axis_report_sha256"],
        "sample_count": len(samples), "duration_s": samples[-1][0], "axes": axes, "waypoints": checks,
        "start_pier_side": start_side,
        "finish": {"observed": finish, "expected_pier_side": side, **end}, "motion_observed": moved,
        "path_within_range": path_pass,
        "slew_trial_pass": (path_pass and moved and end["within_tolerance"]
                            and finish["state"] == "settled" and finish["pier_side"] == side
                            and (configuration is None or configuration["endpoints_match"])
                            and all(check["within_tolerance"] for check in checks)),
    }
    if configuration is not None:
        report["configuration_bracket"] = configuration
    if "interruption" in trial:
        stopped = interruption_report(trial, samples, travel, rate=rate, angle_error=angle_error, time_error=time_error)
        if configuration is not None:
            stopped["checks"]["configuration_endpoints_match"] = configuration["endpoints_match"]
            stopped["stop_trial_pass"] = stopped["stop_trial_pass"] and configuration["endpoints_match"]
        report["interruption"] = stopped
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    parser.add_argument("travel_report", type=Path)
    parser.add_argument("axis_report", type=Path)
    args = parser.parse_args()
    try:
        paths = [path.resolve(strict=True) for path in (args.trial, args.travel_report, args.axis_report)]
        raw, travel, axes = (read_archive_file(path, MAX_TRACE_BYTES) for path in paths)
        report = screen_slew(json.loads(raw), travel, axes, root=paths[0].parent)
        report["trial_sha256"] = sha256(raw).hexdigest()
        output = manifest_bytes(report).decode()
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as error:
        parser.exit(1, f"{error}\n")
    print(output, end="")
    return 0 if report.get("interruption", {}).get("stop_trial_pass", report["slew_trial_pass"]) else 2


if __name__ == "__main__":
    raise SystemExit(main())
