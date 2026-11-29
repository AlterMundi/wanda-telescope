"""Screen WANDA mechanical travel using recorded stop, limit and power-cut trials."""

import argparse
from hashlib import sha256
import json
from math import isclose
from pathlib import Path

from mount.equatorial_bench import finite_number


EVENTS = ("command_stop", "limit_switch", "power_cut")
WATCHDOG_EVENTS = ("owner_stall", "host_power_loss")
SIDES = (("negative", -1), ("positive", 1))


def number(item, key, *, minimum=None):
    value = item[key]
    if not finite_number(value) or (minimum is not None and value < minimum):
        raise ValueError(f"Invalid {key}")
    return value


def trace_settings(value):
    if not isinstance(value, dict) or set(value) != {"measurement", "interval_uncertainty_s"}:
        raise ValueError("Select a stop trace measurement method and interval uncertainty")
    method = value["measurement"]
    if not isinstance(method, str) or not method.strip():
        raise ValueError("Describe how stop trace timing and the motion speed bound were established")
    number(value, "interval_uncertainty_s", minimum=0)
    return value


def trace_allowance(run, positions, seconds_to_rest, approach_lower, angle_error, settings):
    elapsed = run.get("sample_elapsed_s")
    if (
        not isinstance(elapsed, list) or len(elapsed) != len(positions) or not all(map(finite_number, elapsed))
        or elapsed[0] != 0 or elapsed[-1] < seconds_to_rest or any(end <= start for start, end in zip(elapsed, elapsed[1:]))
    ):
        raise ValueError("Stop samples need increasing elapsed times from trigger through verified rest")
    speed_upper = number(run, "motion_speed_upper_deg_s", minimum=0)
    if speed_upper <= 0 or speed_upper < approach_lower:
        raise ValueError("The stop trace speed bound must be positive and cover the measured approach")

    gaps = [end - start + settings["interval_uncertainty_s"] for start, end in zip(elapsed, elapsed[1:])]
    for start, end, gap in zip(positions[:-1], positions[1:], gaps, strict=True):
        travel = abs(end - start)
        upper = speed_upper * gap + 2 * angle_error
        if travel > upper and not isclose(travel, upper, rel_tol=1e-12):
            raise ValueError("Stop samples exceed the selected speed bound after measurement uncertainty")
    largest_gap = max(gaps)
    # Every instant between two samples is at most half a gap from one of them.
    between_samples = speed_upper * (largest_gap / 2)
    if not finite_number(between_samples):
        raise ValueError("The between-sample angular allowance must be finite")
    return between_samples, largest_gap


def reduce_run(run, sign, angle_error, speed_error, trace=None):
    positions = run["positions_deg"]
    if not isinstance(positions, list) or len(positions) < 2 or not all(map(finite_number, positions)):
        raise ValueError("A stop run needs measured positions from trigger to rest")
    along = [sign * value for value in positions]
    if not 0 <= along[0] <= 360 or not all(-360 <= value <= 360 for value in along):
        raise ValueError("Use home-relative mechanical angles and the correct side for each trigger")
    peak, reverse = max(along), min(along)
    rest_verified = run["rest_verified"]
    if type(rest_verified) is not bool:
        raise ValueError("Record whether the axis was observed at rest")
    approach = max(0, number(run, "approach_speed_deg_s", minimum=0) - speed_error)
    seconds_to_rest = number(run, "seconds_to_rest", minimum=0)
    allowance, gap = (0, None) if trace is None else trace_allowance(
        run, positions, seconds_to_rest, approach, angle_error, trace,
    )
    return {
        "trigger": along[0], "peak": peak, "reverse": reverse,
        "excursion_bound": max(peak - along[0], along[0] - reverse) + 2 * angle_error + allowance,
        "speed_lower_bound": approach, "seconds_to_rest": seconds_to_rest,
        "sample_gap_upper_s": gap, "between_samples_deg": allowance,
        "rest_verified": rest_verified,
    }


def inspect_recovery(side):
    keys = ("held_without_drive_power", "no_restart_on_power_return", "requires_local_ack", "new_home_verified_before_motion")
    recovery = side["recovery"]
    if not isinstance(recovery, dict) or set(recovery) != set(keys) or any(type(value) is not bool for value in recovery.values()):
        raise ValueError("Record the observed hold, restart, local acknowledgement and home checks")
    return [key for key in keys if not recovery[key]]


def watchdog_settings(value):
    if not isinstance(value, dict) or set(value) != {
        "timing_measurement", "timing_uncertainty_s", "max_inhibit_delay_s", "max_rest_delay_s",
    }:
        raise ValueError("Select an independent watchdog timing method, uncertainty and both delay bounds")
    method = value["timing_measurement"]
    number(value, "timing_uncertainty_s", minimum=0)
    inhibit, rest = (number(value, key, minimum=0) for key in ("max_inhibit_delay_s", "max_rest_delay_s"))
    if not isinstance(method, str) or not method.strip() or min(inhibit, rest) == 0:
        raise ValueError("Record the watchdog timing method and positive inhibit and rest bounds")
    return value


def screen_watchdog_runs(items, runs, settings, event):
    delays = []
    confirmed = True
    for item, run in zip(items, runs, strict=True):
        delay, verified = item["seconds_to_inhibit"], item["independent_inhibit_verified"]
        if type(verified) is not bool or (verified and delay is None):
            raise ValueError(f"{event}: record whether the independent cut was observed, and its time when verified")
        if delay is not None:
            if not 0 <= number(item, "seconds_to_inhibit", minimum=0) <= run["seconds_to_rest"]:
                raise ValueError(f"{event}: the cut time must be within the retained fault-to-rest trace")
            delays.append(delay)
        confirmed = confirmed and verified

    uncertainty = settings["timing_uncertainty_s"]
    inhibit_upper = max(delays) + uncertainty if delays else None
    rest_upper = max(run["seconds_to_rest"] for run in runs) + uncertainty
    findings = []
    if not confirmed:
        findings.append(f"{event}: independent inhibit was not verified")
    if inhibit_upper is not None and inhibit_upper > settings["max_inhibit_delay_s"]:
        findings.append(f"{event}: fault-to-inhibit time exceeded the selected bound")
    if rest_upper > settings["max_rest_delay_s"]:
        findings.append(f"{event}: fault-to-rest time exceeded the selected bound")
    return {"independent_inhibit_verified": confirmed, "max_fault_to_inhibit_upper_s": inhibit_upper,
            "max_fault_to_rest_upper_s": rest_upper}, findings


def screen_side(side, sign, outer, opposite_outer, *, angle_error, speed_error, requested_speed, reserve, watchdog=None, trace=None):
    traces = side["trials"]
    events = EVENTS if watchdog is None else (*EVENTS, *WATCHDOG_EVENTS)
    if not isinstance(traces, dict) or set(traces) != set(events):
        if watchdog is not None:
            raise ValueError("Selected watchdog evidence needs owner-stall and host-power-loss trials on both axes and directions")
        raise ValueError("Select command-stop, limit-switch and power-cut trials for both directions")

    results = {}
    problems = inspect_recovery(side)
    for event in events:
        items = traces[event]
        if not isinstance(items, list) or not items or not all(isinstance(item, dict) for item in items):
            raise ValueError(f"Record at least one measured or simulated run for {event}")
        runs = [reduce_run(item, sign, angle_error, speed_error, trace) for item in items]
        speed = max(run["speed_lower_bound"] for run in runs)
        max_peak = max(run["peak"] + run["between_samples_deg"] for run in runs) + angle_error
        opposite_peak = max(-run["reverse"] + run["between_samples_deg"] for run in runs) + angle_error
        results[event] = {
            "run_count": len(runs), "approach_speed_lower_bound_deg_s": speed,
            "max_excursion_bound_deg": max(run["excursion_bound"] for run in runs),
            "max_seconds_to_rest": max(run["seconds_to_rest"] for run in runs),
            "observed_peak_upper_deg": max(run["peak"] for run in runs) + angle_error,
            "observed_reverse_upper_deg": -min(run["reverse"] for run in runs) + angle_error,
        }
        if trace is not None:
            results[event].update(
                max_sample_gap_upper_s=max(run["sample_gap_upper_s"] for run in runs),
                max_between_samples_deg=max(run["between_samples_deg"] for run in runs),
                peak_upper_deg=max_peak, reverse_upper_deg=opposite_peak,
            )
        if event in WATCHDOG_EVENTS:
            timings, findings = screen_watchdog_runs(items, runs, watchdog, event)
            results[event].update(timings)
            problems.extend(findings)
        if event == "limit_switch":
            earliest_switch = min(run["trigger"] for run in runs) - angle_error
            latest_switch = max(run["trigger"] for run in runs) + angle_error
        if not all(run["rest_verified"] for run in runs):
            problems.append(f"{event}: rest was not verified")
        if speed < requested_speed:
            problems.append(f"{event}: approach speed did not cover the requested operating rate")
        if max_peak + reserve > outer:
            problems.append(f"{event}: {'bounded' if trace is not None else 'observed'} excursion exceeded the available reserve")
        if opposite_peak + reserve > opposite_outer:
            problems.append(f"{event}: reverse excursion exceeded the opposite reserve")

    switch_stop = latest_switch + results["limit_switch"]["max_excursion_bound_deg"]
    if switch_stop + reserve > outer:
        problems.append("limit_switch: combined trigger and stop bounds exceeded the available reserve")
    controllable_excursion = max(results[event]["max_excursion_bound_deg"] for event in events if event != "limit_switch")
    candidate = min(earliest_switch, outer) - controllable_excursion - reserve
    if candidate <= 0:
        problems.append("The measured bounds leave no travel past home on this side")
    return {
        "outer_boundary_along_deg": outer, "earliest_switch_along_deg": earliest_switch,
        "switch_stop_upper_along_deg": switch_stop, "candidate_end_deg": None if problems else sign * candidate,
        "events": results, "findings": problems,
    }


def screen_limits(envelope_bytes, clearance_bytes, trial_bytes):
    envelope, clearance, trial = map(json.loads, (envelope_bytes, clearance_bytes, trial_bytes))
    geometry_sha = sha256(envelope_bytes).hexdigest()
    if clearance.get("envelope_sha256") != geometry_sha:
        raise ValueError("The clearance report must refer to the exact geometry revision")
    if envelope.get("geometry_uncertainty_mm") != clearance.get("geometry_uncertainty_mm"):
        raise ValueError("The clearance report must retain the selected geometry uncertainty")
    if envelope.get("dec_axis_offset_yz_mm") != clearance.get("dec_axis_offset_yz_mm"):
        raise ValueError("The clearance report must retain the selected DEC axis offset")
    kind = trial["provenance"]
    if kind not in ("simulated", "measured"):
        raise ValueError("Select simulated or measured bench evidence")
    if kind == "measured" and (envelope.get("geometry_provenance") != "measured" or clearance.get("geometry_provenance") != "measured"):
        raise ValueError("Measured stopping trials require clearance on measured geometry")
    trace = trace_settings(trial["trace_bounds"]) if "trace_bounds" in trial else None
    if kind == "measured" and trace is None:
        raise ValueError("Measured stopping trials require time and speed bounds between stop samples")
    for key in ("assembly_id", "angle_measurement"):
        if not isinstance(trial[key], str) or not trial[key].strip():
            raise ValueError(f"Record {key}")

    watchdog = watchdog_settings(trial["watchdog"]) if "watchdog" in trial else None
    axes = {}
    for axis in ("ra", "dec"):
        geometry_range = envelope[f"{axis}_range_deg"]
        if (not isinstance(geometry_range, list) or len(geometry_range) != 2 or not all(map(finite_number, geometry_range))
                or not -360 <= geometry_range[0] < 0 < geometry_range[1] <= 360):
            raise ValueError("The clearance ranges must enclose home and stay within one turn")
        record = trial["axes"][axis]
        angle_error = number(record, "position_uncertainty_deg", minimum=0)
        speed_error = number(record, "speed_uncertainty_deg_s", minimum=0)
        speed = number(record, "operating_speed_deg_s", minimum=0)
        reserve = number(record, "reserve_deg", minimum=0)
        if speed == 0 or reserve == 0:
            raise ValueError("Select a positive operating rate and angular reserve")
        outer = {}
        for (name, sign), end in zip(SIDES, geometry_range):
            mechanical = sign * number(record[name], "hard_stop_deg")
            if not 0 < mechanical <= 360:
                raise ValueError("Select a measured hard stop on the expected side of home")
            outer[sign] = min(sign * end, mechanical - angle_error)
        axes[axis] = {
            name: screen_side(record[name], sign, outer[sign], outer[-sign], angle_error=angle_error,
                              speed_error=speed_error, requested_speed=speed, reserve=reserve, watchdog=watchdog, trace=trace)
            for name, sign in SIDES
        }
        axes[axis].update(operating_speed_deg_s=speed, reserve_deg=reserve,
                          position_uncertainty_deg=angle_error, speed_uncertainty_deg_s=speed_error)

    continuous_clearance = clearance.get("continuous_clearance_pass") is True
    ready = continuous_clearance and all(axes[axis][name]["candidate_end_deg"] is not None
                                         for axis in axes for name, _ in SIDES)
    return {
        "schema": "wanda.mount-travel-screen/v1", "input_provenance": kind, "assembly_id": trial["assembly_id"],
        "envelope_sha256": geometry_sha, "clearance_report_sha256": sha256(clearance_bytes).hexdigest(),
        **({"dec_axis_offset_yz_mm": envelope["dec_axis_offset_yz_mm"]} if "dec_axis_offset_yz_mm" in envelope else {}),
        "stop_trial_sha256": sha256(trial_bytes).hexdigest(), "continuous_clearance_pass": continuous_clearance,
        "axes": axes, "candidate_ranges_deg": {
            f"{axis}_range_deg": [axes[axis][name]["candidate_end_deg"] for name, _ in SIDES] for axis in axes
        } if ready else None,
        **({"trace_bounds": trace} if trace is not None else {}),
        **({"watchdog": {**watchdog, "events": list(WATCHDOG_EVENTS), "screen_pass": ready}} if watchdog is not None else {}),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("envelope", type=Path)
    parser.add_argument("clearance_report", type=Path)
    parser.add_argument("stop_trial", type=Path)
    args = parser.parse_args()
    try:
        report = screen_limits(*(path.read_bytes() for path in (args.envelope, args.clearance_report, args.stop_trial)))
        output = json.dumps(report, indent=2, allow_nan=False)
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as error:
        parser.exit(1, f"{error}\n")
    print(output)
    return 0 if report["candidate_ranges_deg"] is not None else 2


if __name__ == "__main__":
    raise SystemExit(main())
