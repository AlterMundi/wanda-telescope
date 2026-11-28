"""Review independent measurements of repeatable WANDA mount homing."""

import argparse
from datetime import datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path

from dev_tools.probe_onstepx import STATUS
from mount.axis_calibration import numeric_axes
from mount.equatorial_bench import finite_number
from mount.onstepx_config_check import MAX_EVIDENCE_BYTES, readback
from utils.observation import OBSERVATION_ID, SHA256_HEX, manifest_bytes
from utils.observation_files import read_archive_file


AXES = ("ra", "dec")
MIN_CYCLES = 10


def utc_time(value):
    recorded = datetime.fromisoformat(value)
    if recorded.utcoffset() != timedelta(0):
        raise ValueError("Use UTC times throughout the homing trial")
    return recorded


def selected_readback(root, selection, kind):
    file, digest = selection["readback"], selection["sha256"]
    if not isinstance(file, str) or not file or not isinstance(digest, str) or not SHA256_HEX.fullmatch(digest):
        raise ValueError("Select an exact controller readback file and digest")
    raw = read_archive_file((root / file).resolve(strict=True), MAX_EVIDENCE_BYTES)
    if sha256(raw).hexdigest() != digest:
        raise ValueError("Controller readback differs from the selected digest")
    when, configuration = readback(raw, "simulated" if kind == "simulated" else "controller-reported")
    report = json.loads(raw)
    flags = STATUS.fullmatch(report["mount"]["status_reply"]).group(1)
    return when, configuration, "H" in flags, report["instrument_axes"]["angles_deg"]


def selected_reports(trial, travel_bytes, configuration_bytes):
    kind, assembly = trial["provenance"], trial["assembly_id"]
    if (
        trial["schema"] != "wanda.mount-homing-trial/v1" or kind not in ("simulated", "measured")
        or not isinstance(assembly, str) or not assembly.strip()
        or not isinstance(trial["angle_measurement"], str) or not trial["angle_measurement"].strip()
    ):
        raise ValueError("Select an assembly, evidence provenance and independent angle reference")
    travel, configuration = map(json.loads, (travel_bytes, configuration_bytes))
    travel_digest, configuration_digest = (sha256(raw).hexdigest() for raw in (travel_bytes, configuration_bytes))
    if (
        travel_digest != trial["travel_report_sha256"] or configuration_digest != trial["configuration_report_sha256"]
        or travel["schema"] != "wanda.mount-travel-screen/v1" or travel["continuous_clearance_pass"] is not True
        or not isinstance(travel["candidate_ranges_deg"], dict)
        or configuration["schema"] != "wanda.onstepx-configuration-comparison/v1"
        or configuration["travel_report_sha256"] != travel_digest
        or configuration["configuration_match"] is not True or configuration["changed_settings"] != {}
        or any((item["assembly_id"], item["input_provenance"]) != (assembly, kind) for item in (travel, configuration))
    ):
        raise ValueError("Select matching travel and unchanged configuration reports for the same assembly and provenance")
    ranges = {axis: travel["candidate_ranges_deg"][f"{axis}_range_deg"] for axis in AXES}
    for lower, upper in ranges.values():
        if not all(map(finite_number, (lower, upper))) or not -360 <= lower < 0 < upper <= 360:
            raise ValueError("The travel report needs mechanical ranges that enclose home")
    return ranges, configuration


def read_cycle(root, cycle, *, kind, baseline, previous, ranges, error):
    started, start_config, start_home, _ = selected_readback(root, cycle["start"], kind)
    ended, finish_config, finish_home, finish_instrument = selected_readback(root, cycle["settled"], kind)
    local_home = utc_time(cycle["local_home_started_at_utc"])
    if not previous < started < local_home < ended:
        raise ValueError("Select distinct, ordered start and settled readbacks around each local home command")
    if start_config != baseline or finish_config != baseline:
        raise ValueError("The homing readbacks must use the selected controller configuration")
    start = numeric_axes(cycle["start"]["mechanical_deg"], AXES, "home trial starting pose")
    finish = numeric_axes(cycle["settled"]["mechanical_deg"], AXES, "independent settled home")
    power_cycle = cycle.get("power_cycle")
    if power_cycle is not None:
        off, on = (utc_time(power_cycle[key]) for key in ("off_at_utc", "restored_at_utc"))
        if not started < off < on < local_home:
            raise ValueError("The recorded power cycle must precede the local home command")
        if not isinstance(power_cycle["evidence"], str) or not power_cycle["evidence"].strip():
            raise ValueError("Identify the evidence for the power cycle and restored-motion check")
    return ended, {
        "id": cycle["id"],
        "start_deg": start, "settled_deg": finish,
        "start_readback_sha256": cycle["start"]["sha256"], "settled_readback_sha256": cycle["settled"]["sha256"],
        "start_readback_at_utc": started.isoformat(), "settled_readback_at_utc": ended.isoformat(),
        "settled_instrument_deg": finish_instrument, "controller_reported_home": finish_home,
        "seconds_to_settled_readback": (ended - local_home).total_seconds(),
        "started_away_from_home": not start_home and any(abs(start[axis]) > error[axis] for axis in AXES),
        "endpoints_inside_travel": all(
            ranges[axis][0] + error[axis] <= pose[axis] <= ranges[axis][1] - error[axis]
            for axis in AXES for pose in (start, finish)
        ),
        "power_cycle": power_cycle is not None,
        "restored_without_motion": None if power_cycle is None else power_cycle["restored_without_motion"] is True,
    }


def assess_homing(root, trial, travel_bytes, configuration_bytes):
    ranges, configuration = selected_reports(trial, travel_bytes, configuration_bytes)
    kind = trial["provenance"]
    reference = trial["configuration_readback"]
    reference_time, baseline, _, _ = selected_readback(root, reference, kind)
    if reference["sha256"] != configuration["current_readback_sha256"] or reference_time != utc_time(configuration["read_at_utc"]):
        raise ValueError("Use the exact current readback from the selected configuration comparison")

    tolerance = numeric_axes(trial["tolerance_deg"], AXES, "home tolerance")
    error = numeric_axes(trial["uncertainty_deg"], AXES, "measurement uncertainty")
    if any(not 0 <= error[axis] < tolerance[axis] < 180 for axis in AXES):
        raise ValueError("Select positive home tolerances larger than the measurement uncertainty")
    selected = trial["cycles"]
    if not isinstance(selected, list) or not selected:
        raise ValueError("Select the recorded home cycles")
    ids = [cycle["id"] for cycle in selected]
    if any(not isinstance(key, str) or not OBSERVATION_ID.fullmatch(key) for key in ids) or len(set(ids)) != len(ids):
        raise ValueError("Use distinct home cycle IDs")
    cycles, previous = [], reference_time
    for cycle in selected:
        previous, result = read_cycle(root, cycle, kind=kind, baseline=baseline, previous=previous, ranges=ranges, error=error)
        cycles.append(result)

    axes = {}
    for axis in AXES:
        starts = [cycle["start_deg"][axis] for cycle in cycles]
        homes = [cycle["settled_deg"][axis] for cycle in cycles]
        repeatability = max(homes) - min(homes) + 2 * error[axis]
        home_error = max(map(abs, homes)) + error[axis]
        axes[axis] = {
            "start_span_deg": [min(starts), max(starts)],
            "starts_on_both_sides": min(starts) < -error[axis] and max(starts) > error[axis],
            "settled_span_deg": [min(homes), max(homes)],
            "repeatability_upper_deg": repeatability, "home_error_upper_deg": home_error,
            "within_tolerance": max(repeatability, home_error) <= tolerance[axis],
        }
    power = [cycle for cycle in cycles if cycle["power_cycle"]]
    failures = {
        key: [cycle["id"] for cycle in cycles if not cycle[key]]
        for key in ("started_away_from_home", "endpoints_inside_travel", "controller_reported_home")
    }
    power_ok = bool(power) and all(cycle["restored_without_motion"] for cycle in power)
    return {
        "schema": "wanda.mount-homing-report/v1", "input_provenance": kind, "assembly_id": trial["assembly_id"],
        "travel_report_sha256": trial["travel_report_sha256"],
        "configuration_report_sha256": trial["configuration_report_sha256"],
        "configuration_readback_sha256": reference["sha256"], "firmware": baseline["firmware"],
        "angle_measurement": trial["angle_measurement"], "uncertainty_deg": error, "tolerance_deg": tolerance,
        "cycle_count": len(cycles), "minimum_cycles": MIN_CYCLES, "cycles": cycles, "axes": axes,
        "power_restore_without_motion_before_local_home": power_ok, "failed_cycles": failures,
        "homing_pass": (
            len(cycles) >= MIN_CYCLES and power_ok and not any(failures.values())
            and all(axis["within_tolerance"] and axis["starts_on_both_sides"] for axis in axes.values())
        ),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    parser.add_argument("travel_report", type=Path)
    parser.add_argument("configuration_report", type=Path)
    args = parser.parse_args()
    try:
        paths = [path.resolve(strict=True) for path in (args.trial, args.travel_report, args.configuration_report)]
        raw, travel, configuration = (read_archive_file(path, MAX_EVIDENCE_BYTES) for path in paths)
        result = assess_homing(paths[0].parent, json.loads(raw), travel, configuration)
        result["trial_sha256"] = sha256(raw).hexdigest()
        output = manifest_bytes(result).decode()
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as error:
        parser.exit(1, f"{error}\n")
    print(output, end="")
    return 0 if result["homing_pass"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
