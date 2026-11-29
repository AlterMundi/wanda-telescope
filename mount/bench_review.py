"""Review one WANDA mount assembly and its requested mechanical operating window."""

import argparse
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

from dev_tools.export_pi_observation import load_object
from dev_tools.probe_onstepx import stationary_gem_status
from mount.equatorial_bench import finite_number
from mount.onstepx_config_check import comparison
from mount.onstepx_evidence import (
    MAX_EVIDENCE_BYTES, configuration_identity, numeric_axes, pinned_file, readback, readback_started, utc_time,
)
from mount.slew_trace import MAX_TRACE_BYTES, screen_slew
from mount.travel_limits import SIDES as TRAVEL_DIRECTIONS, WATCHDOG_EVENTS, trace_settings
from utils.observation import OBSERVATION_ID, manifest_bytes
from utils.observation_files import read_archive_file


AXES = ("ra", "dec")
SIDES = ("east", "west")
SCHEMAS = {
    "travel": "wanda.mount-travel-screen/v1",
    "loads": "wanda.mount-static-loads/v1",
    "holding": "wanda.mount-holding-report/v1",
    "configuration": "wanda.onstepx-configuration-comparison/v1",
    "homing": "wanda.mount-homing-report/v1",
    "calibration": "wanda.mount-axis-calibration/v1",
}
RECORDS = {*SCHEMAS, "envelope", "clearance", "baseline_readback", "current_readback"}
CALIBRATION_TARGET_FIELDS = {"target", "candidate_mechanical_deg", "unresolved_target_axes", "selection_sha256"}


def mechanical_range(value, description):
    if (
        not isinstance(value, list) or len(value) != 2 or not all(map(finite_number, value))
        or not -360 <= value[0] < value[1] <= 360
    ):
        raise ValueError(f"Select an ordered mechanical range for {description}")
    return value


def selected_inputs(root, selection):
    kind, assembly = selection["provenance"], selection["assembly_id"]
    sides = selection["pier_sides"]
    reports = selection["reports"]
    if (
        selection["schema"] != "wanda.mount-bench-review-selection/v1" or kind not in ("simulated", "measured")
        or not isinstance(assembly, str) or not OBSERVATION_ID.fullmatch(assembly)
        or not isinstance(sides, list) or not sides or any(side not in SIDES for side in sides)
        or len(set(sides)) != len(sides) or not isinstance(reports, dict) or set(reports) != RECORDS
    ):
        raise ValueError("Select one assembly, its provenance, permitted pier sides and exact bench evidence files")
    raw = {name: pinned_file(root, entry["path"], entry["sha256"]) for name, entry in reports.items()}
    records = {name: load_object(data, name) for name, data in raw.items()}
    hashes = {name: entry["sha256"] for name, entry in reports.items()}
    for name, schema in SCHEMAS.items():
        record = records[name]
        if record["schema"] != schema or (record["assembly_id"], record["input_provenance"]) != (assembly, kind):
            raise ValueError(f"The {name} report needs the selected assembly and provenance")
    return raw, records, hashes


def check_bindings(records, hashes, kind):
    links = {
        "clearance": {"envelope_sha256": "envelope"},
        "travel": {"envelope_sha256": "envelope", "clearance_report_sha256": "clearance"},
        "loads": {"envelope_sha256": "envelope", "travel_report_sha256": "travel"},
        "holding": {"travel_report_sha256": "travel", "static_load_report_sha256": "loads"},
        "configuration": {"travel_report_sha256": "travel", "current_readback_sha256": "baseline_readback"},
        "homing": {"travel_report_sha256": "travel", "configuration_report_sha256": "configuration",
                   "configuration_readback_sha256": "baseline_readback"},
        "calibration": {"travel_report_sha256": "travel"},
    }
    for name, fields in links.items():
        if any(records[name][field] != hashes[reference] for field, reference in fields.items()):
            raise ValueError(f"The {name} report does not pin the selected inputs")
    if any(records[name].get("geometry_provenance") != kind for name in ("envelope", "clearance")):
        raise ValueError("The envelope and clearance report must use the selected geometry provenance")
    offset = records["envelope"].get("dec_axis_offset_yz_mm")
    if any(records[name].get("dec_axis_offset_yz_mm") != offset for name in ("clearance", "travel", "loads")):
        raise ValueError("The selected clearance, travel and loads must retain the same DEC axis offset")


def controller_comparison(raw, records, hashes, kind, assembly):
    baseline, current = (raw[name] for name in ("baseline_readback", "current_readback"))
    provenance = "controller-reported" if kind == "measured" else "simulated"
    baseline_at, baseline_configuration = readback(baseline, provenance)
    binding = records["calibration"]["configuration_binding"]
    initial = records["configuration"]
    if (
        initial["configuration_match"] is not True or initial["changed_settings"] != {}
        or utc_time(initial["read_at_utc"]) != baseline_at
        or utc_time(binding["baseline_at_utc"]) != baseline_at
        or binding["baseline_readback_sha256"] != hashes["baseline_readback"]
        or binding["configuration_report_sha256"] != hashes["configuration"]
        or binding["controller_configuration_sha256"] != configuration_identity(baseline_configuration)
        or any(records[name]["firmware"] != baseline_configuration["firmware"] for name in ("homing", "calibration"))
    ):
        raise ValueError("Homing and calibration must use the selected unchanged controller baseline")
    result = comparison({
        "schema": "wanda.onstepx-bench-selection/v1", "assembly_id": assembly, "provenance": kind,
        "travel_report_sha256": hashes["travel"], "reference_readback_sha256": hashes["baseline_readback"],
    }, raw["travel"], baseline, current)
    current_record = records["current_readback"]
    observed_start = readback_started(current_record, utc_time(result["read_at_utc"]))
    newest_home = max((utc_time(item["settled_readback_at_utc"]) for item in records["homing"]["cycles"]),
                      default=baseline_at)
    if observed_start <= max(baseline_at, newest_home) or not stationary_gem_status(current_record["mount"]["status_reply"]):
        raise ValueError("Collect a new stationary GEM configuration readback after the last home trial")
    return result


def watchdog_stop_bounds(travel):
    if "watchdog" not in travel:
        return {}
    if travel["watchdog"]["screen_pass"] is not True:
        raise ValueError("Select passing watchdog evidence for the proposed travel")
    bounds = {}
    for axis in AXES:
        directions = [travel["axes"][axis][side]["events"] for side, _ in TRAVEL_DIRECTIONS]
        watchdog = [events[name] for events in directions for name in WATCHDOG_EVENTS]
        if any(event["independent_inhibit_verified"] is not True for event in watchdog):
            raise ValueError("The watchdog travel report must verify every independent inhibit")
        excursions = [events[name]["max_excursion_bound_deg"] for events in directions
                      for name in ("command_stop", "power_cut", *WATCHDOG_EVENTS)]
        times = [event["max_fault_to_rest_upper_s"] for event in watchdog]
        if not all(finite_number(value) and value >= 0 for value in (*excursions, *times)):
            raise ValueError("The watchdog travel report needs finite, nonnegative stop bounds")
        bounds[axis] = {"excursion_upper_deg": max(excursions), "fault_to_rest_upper_s": max(times)}
    return bounds


def calibration_basis(record):
    return {key: value for key, value in record.items() if key not in CALIBRATION_TARGET_FIELDS}


def review_watchdog_slews(root, selection, raw, records, speeds):
    if "watchdog_slews" not in selection:
        if selection["provenance"] == "measured" and "watchdog" in records["travel"]:
            raise ValueError("Select both recorded two-axis watchdog faults for the measured operating window")
        return {}
    selected = selection["watchdog_slews"]
    if not isinstance(selected, dict) or set(selected) != set(WATCHDOG_EVENTS) or "watchdog" not in records["travel"]:
        raise ValueError("Select both two-axis watchdog faults and their screened travel")

    calibration = calibration_basis(records["calibration"])
    current = records["current_readback"]
    current_start = readback_started(current, utc_time(current["read_at_utc"]))
    results = {}
    motion_intervals = []
    for event in WATCHDOG_EVENTS:
        entry = selected[event]
        if not isinstance(entry, dict) or set(entry) != {"trial", "calibration"}:
            raise ValueError(f"Select the pinned {event} trace and target calibration")
        trace_ref, axis_ref = entry["trial"], entry["calibration"]
        trace = pinned_file(root, trace_ref["path"], trace_ref["sha256"], limit=MAX_TRACE_BYTES)
        axes = pinned_file(root, axis_ref["path"], axis_ref["sha256"])
        if calibration_basis(load_object(axes, "Target calibration")) != calibration:
            raise ValueError(f"The {event} target must use the selected calibration and controller configuration")

        trial = load_object(trace, "Watchdog slew trace")
        interruption = trial.get("interruption")
        if not isinstance(interruption, dict) or interruption.get("event") != event:
            raise ValueError(f"The selected trace must record {event}")
        trace_root = (root / trace_ref["path"]).resolve(strict=True).parent
        reviewed = screen_slew(trial, raw["travel"], axes, root=trace_root)
        bracket = reviewed["configuration_bracket"]
        after = utc_time(bracket["readback_intervals_utc"]["after"][1])
        if after >= current_start:
            raise ValueError(f"Collect the final stationary readback after the selected {event} trace and readbacks")
        time_error = timedelta(seconds=trial["time_uncertainty_s"])
        motion = (utc_time(bracket["started_at_utc"]) - time_error, utc_time(bracket["ended_at_utc"]) + time_error)
        motion_intervals.append(motion)

        stop = reviewed["interruption"]
        if "trigger_speed" not in stop:
            raise ValueError(f"Select independent speed measurements on both axes at the {event} trigger")
        speeds_reached = stop["trigger_speed"]["absolute_lower_deg_s"]
        sides_covered = all(side in selection["pier_sides"] for side in (
            reviewed["start_pier_side"], reviewed["finish"]["observed"]["pier_side"],
        ))
        results[event] = {
            "trial_sha256": trace_ref["sha256"], "axis_report_sha256": axis_ref["sha256"],
            "motion_interval_utc": [time.isoformat() for time in motion],
            "after_readback_at_utc": after.isoformat(), "interruption": stop,
            "uses_selected_pier_sides": sides_covered,
            "covers_requested_speeds": all(speeds_reached[axis] >= speeds[axis] for axis in AXES),
        }
    earlier, later = sorted(motion_intervals)
    if earlier[1] >= later[0]:
        raise ValueError("Record the watchdog faults in separate slews with disjoint motion intervals")
    return results


def review_bench(root, selection):
    raw, records, hashes = selected_inputs(root, selection)
    kind, assembly = selection["provenance"], selection["assembly_id"]
    check_bindings(records, hashes, kind)
    travel = records["travel"]
    trace = travel.get("trace_bounds")
    if kind == "measured" or trace is not None:
        trace_settings(trace)
    windows = travel["candidate_ranges_deg"]
    if (
        travel["continuous_clearance_pass"] is not True
        or records["clearance"]["continuous_clearance_pass"] is not True or not isinstance(windows, dict)
    ):
        raise ValueError("The selected clearance and stop reports must establish candidate travel")
    stop_bounds = watchdog_stop_bounds(travel)

    requested = selection["operating_ranges_deg"]
    if not isinstance(requested, dict) or set(requested) != set(AXES):
        raise ValueError("Select the requested mechanical RA and DEC ranges")
    speeds = numeric_axes(selection["speed_cap_deg_s"], AXES, "requested independent speed limits")
    calibrated = records["calibration"]
    residuals = numeric_axes(calibrated["max_residual_deg"], AXES, "calibration residual limits")
    uncertainty = numeric_axes(calibrated["measurement_uncertainty_deg"], AXES, "calibration measurement uncertainty")
    if min(*residuals.values(), *uncertainty.values()) < 0:
        raise ValueError("Record nonnegative calibration residual limits and measurement uncertainty")
    areas = {}
    for axis in AXES:
        name = f"{axis}_range_deg"
        outer = mechanical_range(windows[name], f"screened {axis}")
        speed = travel["axes"][axis]["operating_speed_deg_s"]
        wanted = mechanical_range(requested[axis], f"requested {axis}")
        if (
            records["loads"][name] != outer or not outer[0] < 0 < outer[1]
            or not finite_number(speed) or speed <= 0 or speeds[axis] <= 0
        ):
            raise ValueError("Use the exact stop-screened load ranges and positive axis speeds")
        margin = residuals[axis] + uncertainty[axis]
        if not finite_number(margin):
            raise ValueError("The combined calibration margin must be finite")
        by_side = {}
        for side in selection["pier_sides"]:
            if side not in calibrated["models"]:
                by_side[side] = None
                continue
            lower, upper = mechanical_range(calibrated["models"][side][axis]["fit_span_deg"], f"{side} {axis} fit")
            lower, upper = max(outer[0], lower) + margin, min(outer[1], upper) - margin
            by_side[side] = [lower, upper] if lower < upper else None
        areas[axis] = {
            "stop_screen_deg": outer, "calibrated_by_pier_side_deg": by_side,
            "requested_deg": wanted, "home_inside": wanted[0] < 0 < wanted[1],
            "inside_all_calibrated_ranges": all(bounds is not None and bounds[0] <= wanted[0] < wanted[1] <= bounds[1]
                                                for bounds in by_side.values()),
            "requested_speed_cap_deg_s": speeds[axis], "stop_screen_speed_deg_s": speed,
            "within_stop_screen_speed": speeds[axis] <= speed,
        }

    controller = controller_comparison(raw, records, hashes, kind, assembly)
    watchdog_slews = review_watchdog_slews(root, selection, raw, records, speeds)
    checks = {
        "holding": records["holding"]["holding_trial_pass"] is True,
        "homing_and_power_recovery": records["homing"]["homing_pass"] is True,
        "controller_configuration_matches": controller["configuration_match"],
        "requested_ranges_fit": all(area["home_inside"] and area["inside_all_calibrated_ranges"] for area in areas.values()),
        "requested_speeds_fit": all(area["within_stop_screen_speed"] for area in areas.values()),
    }
    if watchdog_slews:
        checks["two_axis_watchdog_stops"] = all(
            result["interruption"]["stop_trial_pass"] and result["covers_requested_speeds"]
            and result["uses_selected_pier_sides"] for result in watchdog_slews.values()
        )
    return {
        "schema": "wanda.mount-bench-review/v1", "input_provenance": kind, "assembly_id": assembly,
        "reports_sha256": hashes, "checked_current_readback_at_utc": controller["read_at_utc"],
        "changed_controller_settings": controller["changed_settings"], "axes": areas,
        "checks": checks, "bench_review_pass": all(checks.values()),
        **({"watchdog_stop_bounds": stop_bounds} if stop_bounds else {}),
        **({"stop_trace_bounds": trace} if trace is not None else {}),
        **({"watchdog_slews": watchdog_slews} if watchdog_slews else {}),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("selection", type=Path)
    args = parser.parse_args()
    try:
        path = args.selection.resolve(strict=True)
        raw = read_archive_file(path, MAX_EVIDENCE_BYTES)
        result = review_bench(path.parent, load_object(raw, "Bench review selection"))
        result["selection_sha256"] = sha256(raw).hexdigest()
        output = manifest_bytes(result).decode()
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as error:
        parser.exit(1, f"{error}\n")
    print(output, end="")
    return 0 if result["bench_review_pass"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
