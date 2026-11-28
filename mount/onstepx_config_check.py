"""Compare fresh OnStepX readback with the controller record selected for a bench trial."""

import argparse
from datetime import datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path

from dev_tools.probe_onstepx import FIRMWARE_REFERENCE, controller_settings
from mount.axis_calibration import AXES, instrument_angles
from mount.equatorial_bench import finite_number
from utils.observation import manifest_bytes
from utils.observation_files import read_archive_file


MAX_EVIDENCE_BYTES = 256 * 1024


def readback(raw, expected_provenance):
    record = json.loads(raw)
    if (
        record["schema"] != "wanda.onstepx-readback/v1" or record["protocol_reference"] != FIRMWARE_REFERENCE
        or record["provenance"] != expected_provenance or record["mount"]["geometry"] != "gem"
        or record["instrument_axes"]["stationary_bracket"] is not True
    ):
        raise ValueError("Use the stationary GEM configuration probe with matching provenance")
    instrument_angles(record["instrument_axes"]["angles_deg"])
    firmware = record["firmware"]
    if firmware["product"] != "On-Step" or any(
        not isinstance(firmware[key], str) or not firmware[key].strip() for key in ("version", "pinmap")
    ):
        raise ValueError("The readback needs OnStepX firmware identity")
    recorded_at = datetime.fromisoformat(record["read_at_utc"])
    if recorded_at.utcoffset() != timedelta(0):
        raise ValueError("The readback needs a UTC time")
    settings = record["configuration"]
    if settings != controller_settings(settings["wire_readback"], record["mount"]["status_reply"]):
        raise ValueError("The configuration does not match its serialized replies")
    return recorded_at, {"firmware": firmware, "settings": settings}


def comparison(selection, travel_bytes, reference_bytes, current_bytes):
    travel = json.loads(travel_bytes)
    kind, assembly = selection["provenance"], selection["assembly_id"]
    travel_sha = sha256(travel_bytes).hexdigest()
    reference_sha = sha256(reference_bytes).hexdigest()
    if (
        selection["schema"] != "wanda.onstepx-bench-selection/v1" or kind not in ("simulated", "measured")
        or not isinstance(assembly, str) or not assembly.strip()
        or travel_sha != selection["travel_report_sha256"] or reference_sha != selection["reference_readback_sha256"]
        or travel["schema"] != "wanda.mount-travel-screen/v1" or travel["input_provenance"] != kind
        or travel["assembly_id"] != assembly or travel["continuous_clearance_pass"] is not True
        or not isinstance(travel["candidate_ranges_deg"], dict)
    ):
        raise ValueError("Select the exact reference readback and a screened travel report for this assembly and provenance")
    for axis, _ in AXES:
        limits = travel["candidate_ranges_deg"][f"{axis}_range_deg"]
        if not isinstance(limits, list) or len(limits) != 2 or not all(map(finite_number, limits)) or not -360 <= limits[0] < 0 < limits[1] <= 360:
            raise ValueError("The selected bench report needs candidate mechanical ranges")
    provenance = "simulated" if kind == "simulated" else "controller-reported"
    reference_time, reference = readback(reference_bytes, provenance)
    current_time, current = readback(current_bytes, provenance)
    if current_time <= reference_time:
        raise ValueError("Use a new readback recorded after the bench reference")

    fields = {
        "firmware": (reference["firmware"], current["firmware"]),
        "configuration": (reference["settings"]["wire_readback"], current["settings"]["wire_readback"]),
        "status_settings": tuple({key: record["settings"][key] for key in ("auto_home_at_boot", "flip_home_mode")}
                                 for record in (reference, current)),
    }
    changes = {
        f"{section}.{key}": {"bench": previous.get(key), "current": latest.get(key)}
        for section, (previous, latest) in fields.items()
        for key in sorted(previous.keys() | latest.keys()) if previous.get(key) != latest.get(key)
    }
    return {
        "schema": "wanda.onstepx-configuration-comparison/v1", "input_provenance": kind, "assembly_id": assembly,
        "travel_report_sha256": travel_sha, "reference_readback_sha256": reference_sha,
        "current_readback_sha256": sha256(current_bytes).hexdigest(),
        "reference_at_utc": reference_time.isoformat(), "read_at_utc": current_time.isoformat(),
        "configuration_match": not changes, "changed_settings": changes,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("selection", "travel_report", "reference", "current"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    try:
        selection, travel, reference, current = (
            read_archive_file(path.resolve(strict=True), MAX_EVIDENCE_BYTES)
            for path in (args.selection, args.travel_report, args.reference, args.current)
        )
        result = comparison(json.loads(selection), travel, reference, current)
        result["selection_sha256"] = sha256(selection).hexdigest()
        output = manifest_bytes(result).decode()
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as error:
        parser.exit(1, f"{error}\n")
    print(output, end="")
    return 0 if result["configuration_match"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
