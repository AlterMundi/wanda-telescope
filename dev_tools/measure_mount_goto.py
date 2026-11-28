"""Assess a series of WANDA GoTo trials using settled, plate-solved exposures."""

import argparse
from datetime import timedelta
from hashlib import sha256
from itertools import combinations
import math
from pathlib import Path

from PIL import Image

from dev_tools.export_pi_observation import load_object
from dev_tools.measure_mount_astrometry import (
    MAX_SELECTION_BYTES, exposure_midpoint, frame_optics, object_list, pointing_error, solve_frame,
)
from dev_tools.probe_onstepx import checked_coordinates, stationary_gem_status
from mount.axis_calibration import SIDES
from mount.equatorial_bench import finite_number
from mount.onstepx_evidence import configuration_identity, pinned_file, readback, readback_started, utc_time
from utils.observation import OBSERVATION_ID, manifest_bytes
from utils.observation_files import read_archive_file


MIN_POINTINGS = 5


def target_margin(frame, target):
    from astropy.wcs import NoConvergence

    try:
        x, y = map(float, frame.wcs.world_to_pixel(target))
    except NoConvergence:
        return None
    if not math.isfinite(x) or not math.isfinite(y):
        return None
    width, height = frame.result["image_size_px"]
    return min(x + 0.5, width - 0.5 - x, y + 0.5, height - 0.5 - y)


def settled_trial(root, selection, assembly_id, kind, allowed_sides):
    slew = load_object(pinned_file(root, selection["slew_report"], selection["slew_report_sha256"]), "GoTo slew report")
    expected_provenance = "simulated" if kind == "simulated" else "measured"
    if (
        slew["schema"] != "wanda.mount-slew-screen/v1" or slew["assembly_id"] != assembly_id
        or slew["input_provenance"] != expected_provenance
    ):
        raise ValueError("The slew report must use the selected assembly and provenance")
    bracket = slew.get("configuration_bracket")
    if not isinstance(bracket, dict):
        raise ValueError("Use a configuration-bound slew report with settled endpoint evidence")

    after = selection["settled_readback"]
    if after["sha256"] != bracket["after_sha256"]:
        raise ValueError("Use the exact settled controller readback selected by the slew report")
    raw = pinned_file(root, after["readback"], after["sha256"])
    finished, configuration = readback(raw, "simulated" if kind == "simulated" else "controller-reported")
    observation = load_object(raw, "Settled controller readback")
    started = readback_started(observation, finished)
    side = slew["finish"]["observed"]["pier_side"]
    if (
        side not in allowed_sides or not stationary_gem_status(observation["mount"]["status_reply"], pier_side=side)
        or configuration_identity(configuration) != bracket["controller_configuration_sha256"]
        or [started, finished] != list(map(utc_time, bracket["readback_intervals_utc"]["after"]))
    ):
        raise ValueError("The settled readback must confirm the selected configuration, pier side and interval")
    coordinates = observation["reported_coordinates"]
    return slew, finished, side, checked_coordinates(coordinates["ra"], coordinates["declination"])


def assess_pointing(root, item, selection, limits):
    from astropy.coordinates import SkyCoord

    slew, read_finished, side, reported = settled_trial(
        root, item, selection["assembly_id"], selection["provenance"], selection["allowed_pier_sides"],
    )
    frame = solve_frame(root, item, selection["node_id"], selection["provenance"])
    pointing = pointing_error(frame, item["target_icrs_deg"])
    target = SkyCoord(*item["target_icrs_deg"], unit="deg", frame="icrs")
    margin = target_margin(frame, target)
    uncertainty = item["solution_uncertainty_arcsec"]
    if not finite_number(uncertainty) or uncertainty < 0:
        raise ValueError("Select a nonnegative pointing solution uncertainty")

    midpoint = exposure_midpoint(frame.observation)
    half_exposure = timedelta(microseconds=frame.observation["exposure_us"]) / 2
    exposure_started = utc_time(frame.observation["started_at_utc"])
    exposure_received = utc_time(frame.observation["completed_at_utc"])
    commanded = utc_time(item["commanded_at_utc"])
    bracket = slew["configuration_bracket"]
    motion_started, settled = (utc_time(bracket[key]) for key in ("started_at_utc", "ended_at_utc"))
    before_ended = utc_time(bracket["readback_intervals_utc"]["before"][1])
    if not before_ended < commanded <= motion_started < settled < read_finished <= exposure_started:
        raise ValueError("Order the command and slew between the controller reads, before the exposure start")
    if midpoint + half_exposure > exposure_received:
        raise ValueError("The saved frame must follow the full recorded exposure")
    delay = (exposure_started - read_finished).total_seconds()
    error_bound = float(pointing["pointing_error_arcsec"]) + uncertainty
    return target, frame, {
        **pointing, "command_id": item["command_id"], "pier_side": side,
        "commanded_at_utc": item["commanded_at_utc"], "observed_settled_at_utc": bracket["ended_at_utc"],
        "settled_readback_sha256": item["settled_readback"]["sha256"], "slew_report_sha256": item["slew_report_sha256"],
        "travel_report_sha256": slew["travel_report_sha256"],
        "controller_configuration_sha256": bracket["controller_configuration_sha256"],
        "controller_reported_coordinates": reported, "observed_command_to_settle_s": (settled - commanded).total_seconds(),
        "exposure_delay_after_readback_s": delay, "target_margin_px": margin,
        "solution_uncertainty_arcsec": uncertainty, "pointing_error_upper_arcsec": error_bound,
        "checks": {
            "settled_slew_inside_travel": (slew["slew_trial_pass"] is True and bracket["endpoints_match"] is True
                                          and slew["finish"]["observed"]["state"] == "settled"
                                          and slew["finish"]["expected_pier_side"] == side),
            "exposure_delay": delay <= limits["max_exposure_delay_s"],
            "sky_error": error_bound <= limits["max_pointing_error_arcsec"],
            "target_in_frame_with_margin": margin is not None and margin > 0 and margin >= limits["min_target_margin_px"],
        },
    }


def measure_goto(root, selection):
    kind = selection["provenance"]
    if selection["schema"] != "wanda.mount-goto-trial/v1" or kind not in ("physical", "simulated"):
        raise ValueError("Select a simulated or physical WANDA GoTo trial")
    identifiers = (selection["node_id"], selection["assembly_id"])
    if any(not isinstance(value, str) or not OBSERVATION_ID.fullmatch(value) for value in identifiers):
        raise ValueError("Select the WANDA node and mount assembly by ID")
    sides = selection["allowed_pier_sides"]
    if not isinstance(sides, list) or not sides or any(side not in SIDES for side in sides) or len(set(sides)) != len(sides):
        raise ValueError("Select the distinct allowed pier sides")
    limits = {key: selection[key] for key in (
        "max_pointing_error_arcsec", "min_target_margin_px", "max_exposure_delay_s", "min_target_separation_deg",
    )}
    if (not all(map(finite_number, limits.values())) or limits["min_target_margin_px"] < 0
            or min(limits["max_pointing_error_arcsec"], limits["max_exposure_delay_s"]) <= 0
            or not 0 < limits["min_target_separation_deg"] <= 180):
        raise ValueError("Select finite pointing, timing, target separation and image margin limits")

    trials = object_list(selection["pointings"], "GoTo pointings")
    command_ids = [item["command_id"] for item in trials]
    if not command_ids or any(not isinstance(value, str) or not OBSERVATION_ID.fullmatch(value) for value in command_ids):
        raise ValueError("Select recorded GoTo commands by ID")
    if len(set(command_ids)) != len(command_ids):
        raise ValueError("Select distinct GoTo command IDs")
    targets, frames, points = zip(*(assess_pointing(root, item, selection, limits) for item in trials))
    for key in ("capture_id", "slew_report_sha256", "settled_readback_sha256"):
        if len({point[key] for point in points}) != len(points):
            raise ValueError("Each GoTo needs a distinct slew, settled readback and exposure")
    if any(frame_optics(frame) != frame_optics(frames[0]) for frame in frames[1:]):
        raise ValueError("Use the same optics, orientation and camera mode throughout the GoTo trial")
    for key in ("travel_report_sha256", "controller_configuration_sha256"):
        if len({point[key] for point in points}) != 1:
            raise ValueError("Use the same screened travel and controller configuration throughout the GoTo trial")
    if any(utc_time(first["completed_at_utc"]) >= utc_time(second["commanded_at_utc"])
           for first, second in zip(points, points[1:])):
        raise ValueError("Each image must finish before the next recorded GoTo command")

    closest = min((float(first.separation(second).deg) for first, second in combinations(targets, 2)), default=None)
    observed_sides = sorted({point["pier_side"] for point in points})
    checks = {
        "enough_pointings": len(points) >= MIN_POINTINGS,
        "targets_separated": closest is not None and closest >= limits["min_target_separation_deg"],
        "all_selected_pier_sides_observed": set(observed_sides) == set(sides),
        "all_pointings_pass": all(all(point["checks"].values()) for point in points),
    }
    return {
        "schema": "wanda.mount-goto-report/v1", "provenance": kind, "node_id": identifiers[0],
        "assembly_id": identifiers[1], "limits": limits, "observed_pier_sides": observed_sides,
        "minimum_target_separation_deg": closest, "pointings": list(points),
        "worst_pointing_error_upper_arcsec": max(point["pointing_error_upper_arcsec"] for point in points),
        "longest_observed_command_to_settle_s": max(point["observed_command_to_settle_s"] for point in points),
        "checks": checks, "goto_trial_pass": all(checks.values()),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path, help="Private GoTo selection with pinned slew, controller and WCS evidence")
    args = parser.parse_args()
    try:
        from astropy.wcs import NoConvergence, WcsError
    except ImportError:
        parser.exit(1, "Install Astropy in the measurement environment to use this command.\n")
    try:
        path = args.trial.resolve(strict=True)
        raw = read_archive_file(path, MAX_SELECTION_BYTES)
        result = measure_goto(path.parent, load_object(raw, "GoTo trial"))
        result["trial_sha256"] = sha256(raw).hexdigest()
        output = manifest_bytes(result).decode()
    except (OSError, ValueError, KeyError, TypeError, OverflowError, WcsError, NoConvergence, Image.DecompressionBombError) as error:
        parser.exit(1, f"{error}\n")
    print(output, end="")
    return 0 if result["goto_trial_pass"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
