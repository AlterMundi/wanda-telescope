"""Screen WANDA mechanical travel using recorded stop, limit and power-cut trials."""

import argparse
from hashlib import sha256
import json
from pathlib import Path

from mount.equatorial_bench import finite_number


EVENTS = ("command_stop", "limit_switch", "power_cut")
SIDES = (("negative", -1), ("positive", 1))


def number(item, key, *, minimum=None):
    value = item[key]
    if not finite_number(value) or (minimum is not None and value < minimum):
        raise ValueError(f"Invalid {key}")
    return value


def reduce_run(run, sign, angle_error, speed_error):
    positions = run["positions_deg"]
    if not isinstance(positions, list) or len(positions) < 2 or not all(map(finite_number, positions)):
        raise ValueError("A stop run needs measured positions from trigger to rest")
    along = [sign * value for value in positions]
    if not 0 <= along[0] <= 360 or not all(-360 <= value <= 360 for value in along):
        raise ValueError("Use home-relative mechanical angles and the correct side for each trigger")
    # The trigger is included in the trace. Any return after a farther peak
    # therefore leaves the worst outward excursion visible in the result.
    peak, reverse = max(along), min(along)
    rest_verified = run["rest_verified"]
    if type(rest_verified) is not bool:
        raise ValueError("Record whether the axis was observed at rest")
    return {
        "trigger": along[0], "peak": peak, "reverse": reverse,
        "excursion_bound": max(peak - along[0], along[0] - reverse) + 2 * angle_error,
        "speed_lower_bound": max(0, number(run, "approach_speed_deg_s", minimum=0) - speed_error),
        "seconds_to_rest": number(run, "seconds_to_rest", minimum=0),
        "rest_verified": rest_verified,
    }


def inspect_recovery(side):
    keys = ("held_without_drive_power", "no_restart_on_power_return", "requires_local_ack", "new_home_verified_before_motion")
    recovery = side["recovery"]
    if not isinstance(recovery, dict) or set(recovery) != set(keys) or any(type(value) is not bool for value in recovery.values()):
        raise ValueError("Record the observed hold, restart, local acknowledgement and home checks")
    return [key for key in keys if not recovery[key]]


def screen_side(side, sign, outer, opposite_outer, *, angle_error, speed_error, requested_speed, reserve):
    traces = side["trials"]
    if not isinstance(traces, dict) or set(traces) != set(EVENTS):
        raise ValueError("Select command-stop, limit-switch and power-cut trials for both directions")

    results = {}
    problems = inspect_recovery(side)
    for event in EVENTS:
        items = traces[event]
        if not isinstance(items, list) or not items or not all(isinstance(item, dict) for item in items):
            raise ValueError(f"Record at least one measured or simulated run for {event}")
        runs = [reduce_run(item, sign, angle_error, speed_error) for item in items]
        speed = max(run["speed_lower_bound"] for run in runs)
        max_peak = max(run["peak"] for run in runs) + angle_error
        opposite_peak = -min(run["reverse"] for run in runs) + angle_error
        results[event] = {
            "run_count": len(runs), "approach_speed_lower_bound_deg_s": speed,
            "max_excursion_bound_deg": max(run["excursion_bound"] for run in runs),
            "max_seconds_to_rest": max(run["seconds_to_rest"] for run in runs),
            "observed_peak_upper_deg": max_peak,
            "observed_reverse_upper_deg": opposite_peak,
        }
        if event == "limit_switch":
            earliest_switch = min(run["trigger"] for run in runs) - angle_error
            latest_switch = max(run["trigger"] for run in runs) + angle_error
        if not all(run["rest_verified"] for run in runs):
            problems.append(f"{event}: rest was not verified")
        if speed < requested_speed:
            problems.append(f"{event}: approach speed did not cover the requested operating rate")
        if max_peak + reserve > outer:
            problems.append(f"{event}: observed excursion exceeded the available reserve")
        if opposite_peak + reserve > opposite_outer:
            problems.append(f"{event}: reverse excursion exceeded the opposite reserve")

    switch_stop = latest_switch + results["limit_switch"]["max_excursion_bound_deg"]
    if switch_stop + reserve > outer:
        problems.append("limit_switch: combined trigger and stop bounds exceeded the available reserve")
    controllable_excursion = max(results[event]["max_excursion_bound_deg"] for event in ("command_stop", "power_cut"))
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
    kind = trial["provenance"]
    if kind not in ("simulated", "measured"):
        raise ValueError("Select simulated or measured bench evidence")
    if kind == "measured" and (envelope.get("geometry_provenance") != "measured" or clearance.get("geometry_provenance") != "measured"):
        raise ValueError("Measured stopping trials require clearance on measured geometry")
    for key in ("assembly_id", "angle_measurement"):
        if not isinstance(trial[key], str) or not trial[key].strip():
            raise ValueError(f"Record {key}")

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
                              speed_error=speed_error, requested_speed=speed, reserve=reserve)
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
        "stop_trial_sha256": sha256(trial_bytes).hexdigest(), "continuous_clearance_pass": continuous_clearance,
        "axes": axes, "candidate_ranges_deg": {
            f"{axis}_range_deg": [axes[axis][name]["candidate_end_deg"] for name, _ in SIDES] for axis in axes
        } if ready else None,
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
