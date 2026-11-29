"""Assess sidereal tracking from independent axis measurements and WANDA timing evidence."""

import argparse
from datetime import timedelta
from hashlib import sha256
from itertools import pairwise
from pathlib import Path

from PIL import Image

from dev_tools.export_pi_observation import load_object
from dev_tools.measure_mount_astrometry import exposure_midpoint, object_list
from dev_tools.probe_onstepx import FIRMWARE_REFERENCE, FIRMWARE_VERSION, STATUS, decode_mount_status
from mount.axis_calibration import SIDES
from mount.equatorial_bench import SIDEREAL_RATE_DEG_S
from mount.onstepx_evidence import MAX_EVIDENCE_BYTES, numeric_axes, pinned_file, readback_started, utc_time
from mount.slew_trace import AXES, axis_path
from mount.travel_limits import number
from utils.observation import OBSERVATION_ID, SHA256_HEX, manifest_bytes
from utils.observation_files import load_archive, read_archive_file


def measured_sample(root, item, *, provenance, pier_side, time_error):
    raw = pinned_file(root, item["readback"], item["sha256"])
    reading = load_object(raw, "Tracking status readback")
    firmware = reading["firmware"]
    if (
        reading["schema"] != "wanda.onstepx-readback/v1" or reading["status_bracket"] is not True
        or reading["protocol_reference"] != FIRMWARE_REFERENCE
        or reading["provenance"] != provenance or firmware["product"] != "On-Step"
        or any(not isinstance(firmware[key], str) or not firmware[key].strip() for key in ("version", "pinmap"))
        or not FIRMWARE_VERSION.fullmatch(firmware["version"])
    ):
        raise ValueError("Use status-bracketed OnStepX readbacks with matching provenance and firmware")
    status = reading["mount"]["status_reply"]
    mount = decode_mount_status(status)
    if manifest_bytes(mount) != manifest_bytes(reading["mount"]):
        raise ValueError("The decoded mount state differs from the packed OnStepX reply")
    status_flags = STATUS.fullmatch(status).group(1)
    # Test ordinary sidereal motion on a fixed pier side with guiding and
    # tracking-model compensation off. PEC state remains visible in each sample.
    tracking = (
        mount["geometry"] == "gem" and mount["pier_side"] == pier_side and mount["park"] == "unparked"
        and mount["tracking"] and not mount["goto_active"] and mount["error_code"] == 0
        and not any(flag in status_flags for flag in "hGgrst(Okw")
    )
    measured = utc_time(item["measured_at_utc"])
    ended = utc_time(reading["read_at_utc"])
    start_status, end_status = map(utc_time, reading["status_interval_utc"])
    if not (
        readback_started(reading, ended) <= start_status <= measured - time_error <= measured + time_error <= end_status <= ended
    ):
        raise ValueError("The independent angle measurement and its time uncertainty must fit within its readback")
    angles = numeric_axes(item["mechanical_deg"], AXES, "independent mechanical positions")
    if any(abs(value) > 360 for value in angles.values()):
        raise ValueError("Use home-relative mechanical angles within one turn")
    return firmware, measured, angles, status, tracking


def exposure_report(root, selection, evidence, start, end):
    path, digest = evidence["bundle"], evidence["manifest_sha256"]
    if not isinstance(path, str) or not path or not isinstance(digest, str) or not SHA256_HEX.fullmatch(digest):
        raise ValueError("Select an exact WANDA observation bundle and manifest SHA-256")
    _, observation, _ = load_archive(root / path, selection["node_id"], digest)
    if observation["provenance"]["kind"] != selection["provenance"]:
        raise ValueError("The selected exposure and tracking trial must use the same provenance")
    exposure_midpoint(observation)
    opened = utc_time(observation["started_at_utc"])
    closed = opened + timedelta(microseconds=observation["exposure_us"])
    if closed > utc_time(observation["completed_at_utc"]):
        raise ValueError("The full exposure must finish before the image was received")
    return {
        "capture_id": observation["capture_id"], "manifest_sha256": digest,
        "image_sha256": observation["image"]["sha256"], "exposure_us": observation["exposure_us"],
        "exposure_interval_utc": [opened.isoformat(), closed.isoformat()],
        "inside_tracking_samples": start <= opened <= closed <= end,
    }


def rate_interval(change, seconds, angle_uncertainty, time_uncertainty):
    rates = [
        3600 * angle / duration
        for angle in (change - 2 * angle_uncertainty, change + 2 * angle_uncertainty)
        for duration in (seconds - 2 * time_uncertainty, seconds + 2 * time_uncertainty)
    ]
    return [min(rates), max(rates)]


def assess_tracking(root, selection):
    provenance, assembly, node, side = (selection[key] for key in ("provenance", "assembly_id", "node_id", "pier_side"))
    if (
        selection["schema"] != "wanda.mount-tracking-rate-trial/v1" or provenance not in ("physical", "simulated")
        or side not in SIDES or any(not isinstance(value, str) or not OBSERVATION_ID.fullmatch(value)
                                    for value in (assembly, node))
    ):
        raise ValueError("Select the WANDA node, assembly, provenance and fixed pier side")
    sign = selection["ra_tracking_sign"]
    if type(sign) is not int or sign not in (-1, 1):
        raise ValueError("Select the expected signed mechanical RA direction")
    travel = load_object(
        pinned_file(root, selection["travel_report"], selection["travel_report_sha256"]), "Tracking travel report",
    )
    if (
        travel["schema"] != "wanda.mount-travel-screen/v1" or travel["assembly_id"] != assembly
        or travel["input_provenance"] != ("measured" if provenance == "physical" else "simulated")
        or travel["continuous_clearance_pass"] is not True or not isinstance(travel["candidate_ranges_deg"], dict)
    ):
        raise ValueError("Use the screened travel of the selected assembly and provenance")
    for key in ("angle_measurement", "speed_cap_source"):
        if not isinstance(selection[key], str) or not selection[key].strip():
            raise ValueError(f"Record the independent {key}")
    criteria = {key: number(selection, key, minimum=0) for key in (
        "time_uncertainty_s", "min_duration_s", "max_gap_s", "max_ra_rate_error_arcsec_s", "max_dec_excursion_arcsec",
    )}
    if any(criteria[key] == 0 for key in criteria if key != "time_uncertainty_s"):
        raise ValueError("Select positive duration, sample gap, RA rate and DEC limits")
    time_uncertainty = criteria["time_uncertainty_s"]
    time_error = timedelta(seconds=time_uncertainty)
    angle_error = numeric_axes(selection["angle_uncertainty_deg"], AXES, "axis uncertainties")
    speed = numeric_axes(selection["speed_cap_deg_s"], AXES, "axis speed caps")
    if any(value < 0 for value in angle_error.values()):
        raise ValueError("Select nonnegative angle uncertainties")

    items = object_list(selection["samples"], "Tracking samples")
    if len(items) < 3 or len({item["sha256"] for item in items}) != len(items):
        raise ValueError("Select at least three distinct tracking samples")
    controller_provenance = "simulated" if provenance == "simulated" else "controller-reported"
    firmware, times, angles, statuses, tracking = zip(*(
        measured_sample(root, item, provenance=controller_provenance, pier_side=side, time_error=time_error)
        for item in items
    ))
    if any(identity != firmware[0] for identity in firmware[1:]):
        raise ValueError("The tracking readbacks must use the same controller identity")
    elapsed = [(moment - times[0]).total_seconds() for moment in times]
    gaps = [end - start for start, end in pairwise(elapsed)]
    if min(gaps) <= 2 * time_uncertainty:
        raise ValueError("Order measurements with gaps larger than their combined time uncertainty")
    duration_lower = elapsed[-1] - 2 * time_uncertainty
    gap_upper = max(gaps) + 2 * time_uncertainty
    samples = list(zip(elapsed, angles))
    paths = {axis: axis_path(samples, axis, travel, rate=speed[axis], angle_error=angle_error[axis],
                             time_error=time_uncertainty) for axis in AXES}
    ra = [position["ra"] for position in angles]
    dec = [position["dec"] for position in angles]
    target = sign * SIDEREAL_RATE_DEG_S * 3600
    bounds = rate_interval(ra[-1] - ra[0], elapsed[-1], angle_error["ra"], time_uncertainty)
    ra_error = max(abs(rate - target) for rate in bounds)
    dec_excursion = 3600 * (max(dec) - min(dec) + 2 * angle_error["dec"])

    exposures = [exposure_report(root, selection, evidence, times[0] + time_error, times[-1] - time_error)
                 for evidence in object_list(selection.get("exposures", []), "Tracking exposure selections")]
    if len({image["capture_id"] for image in exposures}) != len(exposures):
        raise ValueError("Select distinct tracking exposures")
    checks = {
        "tracking_observed_at_all_samples": all(tracking),
        "duration": duration_lower >= criteria["min_duration_s"],
        "sample_spacing": gap_upper <= criteria["max_gap_s"],
        "travel": all(not axis["inconsistent_intervals"] and not axis["outside_or_unresolved_intervals"]
                      for axis in paths.values()),
        "signed_ra_rate": ra_error <= criteria["max_ra_rate_error_arcsec_s"],
        "no_observed_ra_reversal": all(sign * (end - start) + 2 * angle_error["ra"] >= 0
                                       for start, end in pairwise(ra)),
        "dec_excursion": dec_excursion <= criteria["max_dec_excursion_arcsec"],
        "selected_exposures_inside_samples": all(image["inside_tracking_samples"] for image in exposures),
    }
    return {
        "schema": "wanda.mount-tracking-rate-report/v1", "provenance": provenance, "node_id": node,
        "assembly_id": assembly, "pier_side": side, "firmware": firmware[0],
        "travel_report_sha256": selection["travel_report_sha256"], "criteria": criteria,
        "duration_lower_s": duration_lower, "max_sample_gap_upper_s": gap_upper, "axes": paths,
        "expected_ra_rate_arcsec_s": target, "mean_ra_rate_arcsec_s": 3600 * (ra[-1] - ra[0]) / elapsed[-1],
        "ra_rate_range_arcsec_s": bounds, "ra_rate_error_upper_arcsec_s": ra_error,
        "dec_excursion_upper_arcsec": dec_excursion,
        "samples": [
            {"readback_sha256": item["sha256"], "measured_at_utc": moment.isoformat(), "mechanical_deg": position,
             "status_reply": status, "tracking_state_observed": observed}
            for item, moment, position, status, observed in zip(items, times, angles, statuses, tracking)
        ],
        "exposures": exposures, "checks": checks, "tracking_rate_pass": all(checks.values()),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    args = parser.parse_args()
    try:
        path = args.trial.resolve(strict=True)
        raw = read_archive_file(path, MAX_EVIDENCE_BYTES)
        report = assess_tracking(path.parent, load_object(raw, "Tracking rate trial"))
        report["trial_sha256"] = sha256(raw).hexdigest()
        output = manifest_bytes(report).decode()
    except (OSError, ValueError, KeyError, TypeError, OverflowError, Image.DecompressionBombError) as error:
        parser.exit(1, f"{error}\n")
    print(output, end="")
    return 0 if report["tracking_rate_pass"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
