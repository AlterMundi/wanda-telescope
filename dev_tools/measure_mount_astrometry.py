"""Measure narrow-field pointing and inter-frame drift from pinned WANDA images and FITS WCS."""

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from io import BytesIO
import math
from pathlib import Path

from PIL import Image

from dev_tools.export_pi_observation import load_object
from mount.equatorial_bench import finite_number
from mount.onstepx_evidence import pinned_file, utc_time
from utils.observation import OBSERVATION_ID, SHA256_HEX, manifest_bytes
from utils.observation_files import load_archive, read_archive_file


MAX_WCS_BYTES = 256 * 1024
MAX_SELECTION_BYTES = 256 * 1024


@dataclass
class SolvedFrame:
    observation: dict
    wcs: object
    center: object
    center_px: tuple
    result: dict


def object_list(value, description):
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ValueError(f"{description} must be an array of objects")
    return value


def solve_frame(root, selection, node_id, provenance):
    from astropy.io import fits
    from astropy.wcs import WCS

    for key in ("bundle", "wcs"):
        if not isinstance(selection.get(key), str) or not selection[key]:
            raise ValueError(f"Missing selected {key} path")
    for key in ("manifest_sha256", "wcs_sha256"):
        if not isinstance(selection.get(key), str) or not SHA256_HEX.fullmatch(selection[key]):
            raise ValueError(f"Missing or invalid {key}")

    _, observation, _ = load_archive(root / selection["bundle"], node_id, selection["manifest_sha256"])
    if observation["provenance"]["kind"] != provenance:
        raise ValueError("The observation provenance differs from the selected provenance")
    raw = read_archive_file((root / selection["wcs"]).resolve(strict=True), MAX_WCS_BYTES)
    if sha256(raw).hexdigest() != selection["wcs_sha256"]:
        raise ValueError("WCS bytes do not match the selected revision")

    image = observation["image"]
    width, height = image["width_px"], image["height_px"]
    with fits.open(BytesIO(raw), memmap=False) as hdus:
        header = hdus[0].header.copy()
        if (header.get("IMAGEW"), header.get("IMAGEH")) != (width, height):
            raise ValueError("WCS IMAGEW/IMAGEH do not match the selected JPEG")
        # Astrometry.net's .wcs primary HDU has no data. Supply the shape to WCS only.
        if header.get("NAXIS") == 0:
            header["NAXIS"], header["NAXIS1"], header["NAXIS2"] = 2, width, height
        wcs = WCS(header)
    if not wcs.is_celestial or wcs.pixel_n_dim != 2:
        raise ValueError("Expected a two-dimensional celestial FITS WCS")

    x, y = (width - 1) / 2, (height - 1) / 2
    center = wcs.pixel_to_world(x, y).icrs
    x_neighbor = wcs.pixel_to_world(x + 1, y).icrs
    y_neighbor = wcs.pixel_to_world(x, y + 1).icrs
    scale = [center.separation(neighbor).arcsec for neighbor in (x_neighbor, y_neighbor)]
    if not all(math.isfinite(axis) and axis > 0 for axis in scale):
        raise ValueError("WCS does not have a finite, positive scale at the image center")

    result = {
        "capture_id": observation["capture_id"],
        "started_at_utc": observation["started_at_utc"],
        "completed_at_utc": observation["completed_at_utc"],
        "exposure_us": observation["exposure_us"],
        "analogue_gain": observation["analogue_gain"],
        "image_sha256": image["sha256"],
        "image_size_px": [width, height],
        "manifest_sha256": selection["manifest_sha256"],
        "wcs_sha256": selection["wcs_sha256"],
        "center_icrs_deg": [center.ra.deg, center.dec.deg],
        "center_scale_xy_arcsec_per_px": scale,
        "positive_wcs_y_position_angle_deg": center.position_angle(y_neighbor).deg,
    }
    return SolvedFrame(observation, wcs, center, (x, y), result)


def pointing_error(frame, target):
    from astropy.coordinates import SkyCoord

    if not isinstance(target, list) or len(target) != 2 or any(type(value) not in (int, float) for value in target):
        raise ValueError("Expected target_icrs_deg as [right ascension, declination]")
    ra, dec = target
    if not 0 <= ra < 360 or not -90 <= dec <= 90:
        raise ValueError("Target ICRS coordinates are out of range")
    commanded = SkyCoord(ra=ra, dec=dec, unit="deg", frame="icrs")
    return {**frame.result, "target_icrs_deg": target, "pointing_error_arcsec": commanded.separation(frame.center).arcsec}


def exposure_interval(observation):
    started, exposure = observation["started_at_utc"], observation["exposure_us"]
    if not isinstance(started, str) or type(exposure) is not int or exposure <= 0:
        raise ValueError("Tracking requires a UTC exposure start and measured exposure time")
    provenance = observation["provenance"]
    if provenance["kind"] == "physical" and (
        provenance.get("clock") != "libcamera-and-node-utc" or provenance.get("controls") != "same-frame-libcamera"
    ):
        raise ValueError("Physical tracking requires same-frame libcamera time and exposure")
    start = datetime.fromisoformat(started)
    received = datetime.fromisoformat(observation["completed_at_utc"])
    end = start + timedelta(microseconds=exposure)
    if start.utcoffset() != timedelta(0) or received.utcoffset() != timedelta(0) or end > received:
        raise ValueError("The full tracking exposure must finish before image receipt on the same UTC timebase")
    return start, end


def exposure_midpoint(observation):
    start, end = exposure_interval(observation)
    return start + (end - start) / 2


def frame_optics(frame):
    record = frame.observation
    provenance = record["provenance"]
    orientation = record.get("orientation")
    if orientation is None:
        orientation = {}
    if not isinstance(orientation, dict):
        raise ValueError("Invalid image orientation evidence")
    return (
        frame.result["image_size_px"], record.get("pi_imaging"),
        *(orientation.get(key) for key in ("pixel_origin", "pixel_x", "pixel_y", "mirrored")),
        *(provenance.get(key) for key in ("sensor", "lens", "optics_setup_id")),
    )


def measure_drive_error(samples, selection):
    """Fit drift and one harmonic at an independently specified drive period."""
    import numpy as np

    if not isinstance(selection, dict):
        raise ValueError("Select a drive period and its independent source")
    period = selection.get("period_s")
    source = selection.get("period_source")
    if (type(period) not in (int, float) or not math.isfinite(period) or period < 0.000001
            or not isinstance(source, str) or not source.strip()):
        raise ValueError("Select a finite drive period in seconds and describe its independent source")

    t = np.asarray([sample["elapsed_s"] for sample in samples])
    exposures = np.asarray([sample["exposure_us"] / 1_000_000 for sample in samples])
    offsets = np.asarray([sample["boresight_offset_east_north_arcsec"] for sample in samples])
    duration = float(t[-1])
    max_gap = float(np.max(np.diff(t)))
    longest = float(np.max(exposures))
    holdout = t >= duration - period
    findings = [message for failed, message in (
        (duration / period < 2, "The time span covers fewer than two selected periods"),
        (max_gap > period / 4, "A gap between observations exceeds one quarter of the selected period"),
        (longest > period / 4, "An exposure exceeds one quarter of the selected period"),
        (int((~holdout).sum()) < 5 or int(holdout.sum()) < 4, "Too few samples to fit before and test the final period"),
    ) if failed]
    report = {
        "period_s": period, "period_source": source.strip(), "elapsed_periods": duration / period,
        "max_midpoint_gap_s": max_gap, "longest_exposure_s": longest, "findings": findings, "fit": None,
    }
    if findings:
        return report

    phase = 2 * np.pi * (np.remainder(t, period) / period)
    # Each solved center measures a finite exposure. Average the sinusoid
    # over that exposure instead of treating it as an instantaneous sample.
    average = np.sinc(exposures / period)
    basis = np.column_stack((np.ones(len(t)), (t - t.mean()) / duration, average * np.sin(phase), average * np.cos(phase)))
    coeff, _, rank, _ = np.linalg.lstsq(basis, offsets, rcond=None)
    trained, _, training_rank, _ = np.linalg.lstsq(basis[~holdout], offsets[~holdout], rcond=None)
    if rank != 4 or training_rank != 4:
        findings.append("The sampled phases do not constrain drift and the first harmonic")
        return report

    residual = offsets - basis @ coeff
    validation = offsets[holdout] - basis[holdout] @ trained
    report["fit"] = {
        "drift_east_north_arcsec_per_min": (coeff[1] * (60 / duration)).tolist(),
        "fundamental_peak_to_peak_east_north_arcsec": (2 * np.hypot(coeff[2], coeff[3])).tolist(),
        "residual_rms_east_north_arcsec": np.sqrt(np.mean(residual**2, axis=0)).tolist(),
        "held_out_final_period_rms_east_north_arcsec": np.sqrt(np.mean(validation**2, axis=0)).tolist(),
        "held_out_samples": int(holdout.sum()),
    }
    return report


def measure_tracking(run_id, frames, *, drive_period=None):
    if not isinstance(run_id, str) or not OBSERVATION_ID.fullmatch(run_id):
        raise ValueError("Invalid tracking run ID")
    if len(frames) < 2 or len({frame.result["capture_id"] for frame in frames}) != len(frames):
        raise ValueError("Tracking requires at least two distinct captures")

    reference = frames[0]
    optics = frame_optics(reference)
    start = exposure_midpoint(reference.observation)
    previous = None
    samples = []
    for frame in frames:
        if frame_optics(frame) != optics:
            raise ValueError("Tracking requires an unchanged optical setup, image mode and orientation")
        midpoint = exposure_midpoint(frame.observation)
        if previous is not None and midpoint <= previous:
            raise ValueError("Tracking capture midpoints must be strictly increasing")
        previous = midpoint
        x, y = frame.wcs.world_to_pixel(reference.center)
        dx, dy = float(x) - frame.center_px[0], float(y) - frame.center_px[1]
        width, height = frame.result["image_size_px"]
        if not (-0.5 <= x < width - 0.5 and -0.5 <= y < height - 0.5):
            raise ValueError("The tracking reference center must be visible in every selected frame")
        east, north = reference.center.spherical_offsets_to(frame.center)
        samples.append({
            **frame.result,
            "midpoint_utc": midpoint.isoformat().replace("+00:00", "Z"),
            "elapsed_s": (midpoint - start).total_seconds(),
            "reference_sky_offset_xy_px": [dx, dy],
            "reference_sky_displacement_px": math.hypot(dx, dy),
            "boresight_offset_east_north_arcsec": [east.arcsec, north.arcsec],
            "boresight_displacement_arcsec": reference.center.separation(frame.center).arcsec,
        })

    east, north = zip(*(sample["boresight_offset_east_north_arcsec"] for sample in samples))
    result = {
        "id": run_id,
        "elapsed_s": samples[-1]["elapsed_s"],
        "max_reference_displacement_px": max(sample["reference_sky_displacement_px"] for sample in samples),
        "peak_to_peak_east_north_arcsec": [max(east) - min(east), max(north) - min(north)],
        "samples": samples,
    }
    if drive_period is not None:
        result["drive_model"] = measure_drive_error(samples, drive_period)
    return result


def verify_mechanical_tracking(root, ref, frames, *, node, provenance):
    report = load_object(pinned_file(root, ref["path"], ref["sha256"]), "Mechanical tracking report")
    assembly, side = ref["assembly_id"], ref["pier_side"]
    if (not isinstance(assembly, str) or not OBSERVATION_ID.fullmatch(assembly) or side not in ("east", "west")
            or report.get("schema") != "wanda.mount-tracking-rate-report/v1" or report.get("tracking_rate_pass") is not True
            or tuple(report.get(key) for key in ("node_id", "provenance", "assembly_id", "pier_side")) != (
                node, provenance, assembly, side,
            )):
        raise ValueError("Use a passing mechanical tracking report for the selected node, provenance, assembly and pier side")

    samples = object_list(report["samples"], "Mechanical tracking samples")
    uncertainty = report["criteria"]["time_uncertainty_s"]
    if (len(samples) < 3 or any(sample.get("tracking_state_observed") is not True for sample in samples)
            or not finite_number(uncertainty) or uncertainty < 0):
        raise ValueError("Mechanical tracking must be observed at each sample with a known timestamp error")
    times = [utc_time(sample["measured_at_utc"]) for sample in samples]
    clock_error = timedelta(seconds=uncertainty)
    if any(second - first <= 2 * clock_error for first, second in zip(times, times[1:])):
        raise ValueError("Mechanical tracking samples must be ordered beyond their timestamp error")
    start, end = times[0] + clock_error, times[-1] - clock_error

    selected = object_list(report["exposures"], "Mechanical tracking exposures")
    exposures = {entry["capture_id"]: entry for entry in selected}
    if len(exposures) != len(selected):
        raise ValueError("Mechanical tracking exposures must be distinct")
    for frame in frames:
        capture = exposures.get(frame.result["capture_id"])
        if (capture is None or capture.get("inside_tracking_samples") is not True
                or any(capture.get(key) != frame.result[key] for key in ("manifest_sha256", "image_sha256", "exposure_us"))):
            raise ValueError("Every sky frame needs the exact exposure pinned by the mechanical tracking report")
        opened, closed = exposure_interval(frame.observation)
        if (list(map(utc_time, capture["exposure_interval_utc"])) != [opened, closed]
                or not start <= opened <= closed <= end):
            raise ValueError("The full sky exposure must match its timing within the mechanical tracking samples")
    return {"report_sha256": ref["sha256"], "assembly_id": assembly, "pier_side": side,
            "qualified_sample_interval_utc": [start.isoformat(), end.isoformat()], "matched_exposure_count": len(frames)}


def measure_selection(root, selection):
    node_id, kind = selection.get("node_id"), selection.get("provenance")
    if not isinstance(node_id, str) or not OBSERVATION_ID.fullmatch(node_id):
        raise ValueError("Invalid observation node ID")
    if kind not in ("physical", "simulated"):
        raise ValueError("Select physical or simulated provenance")
    pointing = [
        pointing_error(solve_frame(root, item, node_id, kind), item.get("target_icrs_deg"))
        for item in object_list(selection.get("pointing", []), "Pointing captures")
    ]
    tracking = []
    for run in object_list(selection.get("tracking", []), "Tracking runs"):
        frames = [
            solve_frame(root, item, node_id, kind) for item in object_list(run.get("frames"), "Tracking frames")
        ]
        result = measure_tracking(run.get("id"), frames, drive_period=run.get("drive_period"))
        if "mechanical_tracking" in run:
            result["mechanical_tracking"] = verify_mechanical_tracking(
                root, run["mechanical_tracking"], frames, node=node_id, provenance=kind,
            )
        tracking.append(result)
    if not pointing and not tracking:
        raise ValueError("Select at least one pointing capture or tracking run")
    return {
        "schema": "wanda.mount-astrometry/v1", "node_id": node_id, "provenance": kind,
        "max_pointing_error_arcsec": max((item["pointing_error_arcsec"] for item in pointing), default=None),
        "pointing": pointing, "tracking": tracking,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("selection", type=Path, help="Local JSON selecting exact archives and WCS files")
    args = parser.parse_args()
    try:
        from astropy.wcs import NoConvergence, WcsError
    except ImportError:
        parser.exit(1, "Install Astropy in the measurement environment to use this command.\n")
    try:
        path = args.selection.resolve(strict=True)
        raw = read_archive_file(path, MAX_SELECTION_BYTES)
        result = measure_selection(path.parent, load_object(raw, "Mount astrometry selection"))
        result["selection_sha256"] = sha256(raw).hexdigest()
        output = manifest_bytes(result).decode()
    except (OSError, ValueError, KeyError, TypeError, OverflowError, WcsError, NoConvergence, Image.DecompressionBombError) as error:
        parser.exit(1, f"{error}\n")
    print(output, end="")


if __name__ == "__main__":
    main()
