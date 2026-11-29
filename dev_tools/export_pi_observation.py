"""Export a hash-verified Pi still into a private, offline observation bundle."""

import argparse
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

from camera.pi_still import (
    STILL_PRIVATE_PREFIX, PiStillOpticsMismatch, PiStillProfileMismatch, lens_position_dioptres,
    pixel_vector, positive_gain, positive_integer,
)
from utils.horizon_samples import geometry_from_survey, projection_from_survey
from utils.observation import OBSERVATION_ID, SHA256_HEX, manifest_bytes
from utils.observation_files import load_archive, read_archive_file, sync_path


UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
MAX_COVERAGE_BYTES = 256 * 1024
OPTICAL_ASSEMBLIES = ("bare", "enclosed")


def load_object(raw, description):
    record = json.loads(raw)
    if not isinstance(record, dict):
        raise ValueError(f"{description} must be a JSON object")
    return record


def selected_optical_assembly(record):
    assembly = record.get("optical_assembly")
    if assembly is not None and assembly not in OPTICAL_ASSEMBLIES:
        raise ValueError("Select bare or enclosed optics for optical_assembly")
    return assembly


def select_provenance(source):
    setup = source.get("optics_setup_id")
    pose = source.get("fixed_pose_id")
    if setup is not None and (not isinstance(setup, str) or not OBSERVATION_ID.fullmatch(setup)):
        raise ValueError("Select a valid optics setup ID")
    optics = {} if setup is None else {"optics_setup_id": setup}
    assembly = selected_optical_assembly(source)
    if assembly is not None:
        optics["optical_assembly"] = assembly
    if pose is not None:
        if not isinstance(pose, str) or not OBSERVATION_ID.fullmatch(pose):
            raise ValueError("Select a valid fixed camera pose ID")
        optics["fixed_pose_id"] = pose
    if source.get("kind") == "simulated":
        fixture_id = source.get("fixture_id")
        if not isinstance(fixture_id, str) or not OBSERVATION_ID.fullmatch(fixture_id):
            raise ValueError("A simulated export requires a fixture ID")
        return {"kind": "simulated", "fixture_id": fixture_id, **optics}
    if source.get("kind") != "physical":
        raise ValueError("Select physical or simulated provenance")
    fields = ("sensor", "lens", "clock_source")
    if not all(isinstance(source.get(key), str) and source[key].strip() for key in fields):
        raise ValueError("Physical provenance requires the operator's sensor, lens and clock source")
    return {
        "kind": "physical", "identification": "operator-reported", **optics,
        **{key: source[key].strip() for key in fields},
    }


def measured_field_of_view(source):
    fov = source.get("field_of_view")
    if fov is None:
        return None
    if not isinstance(fov, dict) or set(fov) != {"horizontal_deg", "vertical_deg", "method"}:
        raise ValueError("Field of view requires two angular extents and a measurement method")
    if any(
        type(fov[key]) not in (int, float) or not 0 < fov[key] <= 360
        for key in ("horizontal_deg", "vertical_deg")
    ) or not isinstance(fov["method"], str) or not fov["method"].strip():
        raise ValueError("Invalid measured field of view")
    return fov


def selected_coverage(source):
    field = measured_field_of_view(source)
    selection = source.get("coverage_report")
    if selection is None:
        return field, None
    if not isinstance(selection, dict):
        raise ValueError("Select a local coverage report and its SHA-256")
    path, digest = selection.get("path"), selection.get("sha256")
    if not isinstance(path, str) or not Path(path).is_absolute() or not isinstance(digest, str) or not SHA256_HEX.fullmatch(digest):
        raise ValueError("Select an absolute coverage report path and its SHA-256")
    raw = read_archive_file(Path(path).resolve(strict=True), MAX_COVERAGE_BYTES)
    if sha256(raw).hexdigest() != digest:
        raise ValueError("Coverage report does not match the selected SHA-256")
    report = load_object(raw, "Coverage report")
    reported_field = measured_field_of_view(report)
    if (report.get("schema") != "wanda.fixed-fov/v1" or reported_field is None
            or not all(isinstance(report.get(key), str) and SHA256_HEX.fullmatch(report[key])
                       for key in ("manifest_sha256", "image_sha256"))
            or (field is not None and field != reported_field)):
        raise ValueError("The selected coverage report must pin its calibration frame and supply the declared field of view")
    return reported_field, report


def validate_imaging(imaging):
    if not isinstance(imaging, dict) or set(imaging) != {
        "sensor_model", "sensor_output_size_px", "sensor_bit_depth", "scaler_crop_px", "transform",
    }:
        raise ValueError("Invalid Pi imaging evidence")
    sensor, size, depth, crop, transform = (
        imaging[key] for key in ("sensor_model", "sensor_output_size_px", "sensor_bit_depth", "scaler_crop_px", "transform")
    )
    if (
        (sensor is not None and (not isinstance(sensor, str) or not sensor.strip()))
        or (size is not None and pixel_vector(size, 2) is None)
        or (depth is not None and positive_integer(depth) is None)
        or (crop is not None and pixel_vector(crop, 4, offset_count=2) is None)
        or (transform is not None and (not isinstance(transform, dict) or set(transform) != {"hflip", "vflip", "transpose"}
                                      or any(type(value) is not bool for value in transform.values())))
    ):
        raise ValueError("Invalid Pi imaging evidence")


def optics_profile(observation):
    imaging = observation.get("pi_imaging")
    if imaging is None:
        return None
    validate_imaging(imaging)
    if any(value is None for value in imaging.values()):
        return None
    image, provenance, orientation = (observation[key] for key in ("image", "provenance", "orientation"))
    if type(orientation.get("mirrored")) is not bool:
        return None
    profile = {"pi_imaging": imaging, "image_size_px": [image["width_px"], image["height_px"]],
               "lens": provenance.get("lens"), "mirrored": orientation["mirrored"]}
    assembly = selected_optical_assembly(provenance)
    if assembly is not None:
        profile["optical_assembly"] = assembly
    if "lens_position_dioptres" in observation:
        position = lens_position_dioptres(observation["lens_position_dioptres"])
        if position is None:
            raise ValueError("Invalid same-frame lens position")
        profile["lens_position_dioptres"] = position
    return profile


def matches_optics_profile(observation, expected):
    profile = optics_profile(observation)
    if profile is None or not isinstance(expected, dict):
        return False
    if "lens_position_dioptres" not in expected:
        profile.pop("lens_position_dioptres", None)
    return profile == expected


def verify_coverage(observation, report):
    provenance = observation["provenance"]
    assembly = selected_optical_assembly(provenance)
    if assembly is not None and report.get("assembly") != assembly:
        raise ValueError("The selected coverage report does not match the frame's optical assembly")
    if (
        not provenance.get("optics_setup_id")
        or observation["node_id"] != report.get("node_id") or provenance["kind"] != report.get("provenance")
        or provenance["optics_setup_id"] != report.get("optics_setup_id")
        or not matches_optics_profile(observation, report.get("optics_profile"))
    ):
        raise ValueError("The selected coverage report does not match the frame's optics and imaging profile")
    pose = report.get("fixed_pose_id")
    if pose is not None and (
        not isinstance(pose, str) or not OBSERVATION_ID.fullmatch(pose) or pose != provenance.get("fixed_pose_id")
    ):
        raise ValueError("The selected coverage report does not match the frame's fixed camera pose")


def apply_coverage(observation, report, digest):
    """Apply the selected survey while retaining the original capture and imaging metadata."""
    verify_coverage(observation, report)
    image = observation["image"]
    orientation = {key: value for key, value in observation["orientation"].items()
                   if key not in ("horizon_samples", "zenith_projection")}
    geometry = geometry_from_survey(report, image["width_px"], image["height_px"])
    if geometry is not None:
        orientation["horizon_samples"] = geometry
    projection = projection_from_survey(report)
    if projection is not None:
        if geometry is None:
            raise ValueError("A surveyed zenith projection needs horizon geometry in the stored image")
        orientation["zenith_projection"] = projection
    return {**observation, "field_of_view": measured_field_of_view(report), "orientation": orientation,
            "provenance": {**observation["provenance"], "coverage_report_sha256": digest}}


def select_times(record):
    received_text = record.get("frame_received_at_utc")
    if not isinstance(received_text, str):
        raise ValueError("The frame receipt must have a UTC timestamp")
    received = datetime.fromisoformat(received_text)
    if received.utcoffset() != timedelta(0):
        raise ValueError("The frame receipt must have a UTC timestamp")
    received_utc = received.isoformat().replace("+00:00", "Z")
    frame_wall_clock = record.get("frame_wall_clock_ns")
    if frame_wall_clock is None:
        return None, received_utc
    if positive_integer(frame_wall_clock) is None:
        raise ValueError("Invalid libcamera frame wall-clock value")

    timing = record.get("raspberry_pi_timing")
    if timing is not None:
        if (
            not isinstance(timing, dict) or timing.get("frame_wall_clock_reference") != "first-pixel-readout"
            or positive_integer(timing.get("earliest_start_utc_ns")) is None
        ):
            raise ValueError("Invalid Raspberry Pi frame timing reference")
        exposure = positive_integer(record.get("exposure_us"))
        if exposure is None:
            return None, received_utc
        start_ns = frame_wall_clock - exposure * 1_000
        # A clock step or an old driver reporting µs can invalidate wall time.
        receipt_us = (received - UNIX_EPOCH) // timedelta(microseconds=1)
        if start_ns < timing["earliest_start_utc_ns"] or frame_wall_clock // 1_000 > receipt_us:
            return None, received_utc
        started = UNIX_EPOCH + timedelta(microseconds=start_ns // 1_000)
        return started.isoformat().replace("+00:00", "Z"), received_utc

    # Preserve the original timestamp convention of unmarked v1 records.
    started = UNIX_EPOCH + timedelta(microseconds=frame_wall_clock // 1_000)
    if started > received:
        raise ValueError("The recorded sensor exposure starts after the node received the frame")
    return started.isoformat().replace("+00:00", "Z"), received_utc


def read_verified_pi_still(jpeg):
    """Read an original still and verify the adjacent same-request evidence."""
    sidecar = jpeg.with_name(f"{STILL_PRIVATE_PREFIX}{jpeg.name}.json")
    local_record = sidecar.read_bytes()
    record = load_object(local_record, "Pi frame evidence")
    if record.get("schema") != "wanda.pi-still-evidence/v1":
        raise ValueError("Unsupported Pi frame evidence schema")
    image_bytes = jpeg.read_bytes()
    with Image.open(BytesIO(image_bytes), formats=["JPEG"]) as decoded:
        decoded.load()
        width, height = decoded.size
    image = {
        "byte_count": len(image_bytes), "height_px": height,
        "width_px": width, "sha256": sha256(image_bytes).hexdigest(),
    }
    if record.get("image") != {**image, "name": jpeg.name}:
        raise ValueError("JPEG bytes or dimensions do not match the Pi frame evidence")
    return local_record, record, image, image_bytes


def verify_pi_observation_still(jpeg, observation, archived, *, focus_dioptres=None):
    """Match a physical observation to the original JPEG and its same-request record."""
    evidence, record, _, original = read_verified_pi_still(jpeg)
    digest = sha256(evidence).hexdigest()
    started, completed = select_times(record)
    provenance = observation["provenance"]
    if (
        provenance["kind"] != "physical" or provenance.get("controls") != "same-frame-libcamera"
        or provenance.get("source_record_sha256") != digest or observation["capture_id"] != "pi-" + digest
        or original != archived or (observation["started_at_utc"], observation["completed_at_utc"]) != (started, completed)
        or provenance.get("clock") != ("libcamera-and-node-utc" if started else "node-receipt-utc")
        or any(observation.get(key) != record.get(key)
               for key in ("exposure_us", "analogue_gain", "pi_imaging", "lens_position_dioptres"))
    ):
        raise ValueError("The observation does not match the original Pi still and its capture evidence")
    requested_focus = lens_position_dioptres(record.get("requested_lens_position_dioptres"))
    if focus_dioptres is not None and requested_focus != focus_dioptres:
        raise ValueError("The selected first-light frame did not verify the requested focus position in its original record")
    return digest


def export_pi_observation(jpeg, output, *, node_id, session_id=None, source, still_profile=None, expected_optics=None,
                          focus_dioptres=None):
    """Write one archival observation, with latest.json as the commit marker."""
    for label, key in (("node", node_id), ("session", session_id)):
        if label == "session" and key is None:
            continue
        if not isinstance(key, str) or not OBSERVATION_ID.fullmatch(key):
            raise ValueError(f"Invalid {label} ID")
    provenance = select_provenance(source)
    field_of_view, coverage = selected_coverage(source)
    mirrored = source.get("mirrored", False)
    if type(mirrored) is not bool:
        raise ValueError("The mirrored field must be a boolean")

    local_record, record, image, image_bytes = read_verified_pi_still(jpeg)
    if still_profile is not None and (
        record.get("requested") != still_profile.requested_controls()
        or not still_profile.matches(record.get("exposure_us"), record.get("analogue_gain"))
    ):
        raise PiStillProfileMismatch("profile_readback_failed", "The saved still did not verify the selected capture controls")
    if focus_dioptres is not None and (
        lens_position_dioptres(record.get("requested_lens_position_dioptres")) != focus_dioptres
        or lens_position_dioptres(record.get("lens_position_dioptres")) != focus_dioptres
    ):
        raise PiStillOpticsMismatch("The saved still did not verify the protected focus position")

    started, received = select_times(record)
    evidence_digest = sha256(local_record).hexdigest()
    capture_id = f"pi-{evidence_digest}"
    image.update({"mime_type": "image/jpeg", "path": f"media/{capture_id}.jpg"})
    simulated = provenance["kind"] == "simulated"
    provenance.update({
        "source_record_sha256": evidence_digest,
        "controls": "simulated-values" if simulated else "same-frame-libcamera",
        "clock": "scripted-utc" if simulated else (
            "libcamera-and-node-utc" if started else "node-receipt-utc"
        ),
    })
    observation = {
        "schema": "wanda.observation/v1",
        "node_id": node_id, "capture_id": capture_id, "session_id": session_id,
        "state": "completed", "started_at_utc": started, "completed_at_utc": received,
        "exposure_us": positive_integer(record.get("exposure_us")),
        "analogue_gain": positive_gain(record.get("analogue_gain")),
        "image": image, "provenance": provenance, "field_of_view": field_of_view,
        "orientation": {
            "pixel_origin": "top-left", "pixel_x": "right", "pixel_y": "down",
            "mirrored": mirrored, "sky_solution": None,
        },
    }
    imaging = record.get("pi_imaging")
    if imaging is not None:
        observation["pi_imaging"] = imaging
    if "lens_position_dioptres" in record:
        position = lens_position_dioptres(record["lens_position_dioptres"])
        if position is None:
            raise ValueError("Invalid same-frame lens position")
        observation["lens_position_dioptres"] = position
    if expected_optics is not None:
        if not matches_optics_profile(observation, expected_optics):
            raise PiStillOpticsMismatch("The saved still differs from the selected optics and imaging profile")
    elif imaging is not None:
        validate_imaging(imaging)
    if imaging is not None:
        model = imaging["sensor_model"]
        if not simulated and model is not None and model.casefold() != provenance["sensor"].casefold():
            raise ValueError("The selected sensor does not match the still evidence")
    if coverage is not None:
        observation = apply_coverage(observation, coverage, source["coverage_report"]["sha256"])
    status = {
        "schema": "wanda.node-status/v1",
        "node_id": node_id, "latest_capture_id": capture_id, "camera_ready": False,
        "mode": "fixture" if simulated else "recorded",
        "session": {"id": session_id, "state": "unknown", "completed_images": None, "total_images": None},
    }
    output.mkdir(mode=0o700, exist_ok=False)
    (output / "media").mkdir()
    (output / image["path"]).write_bytes(image_bytes)
    (output / "status.json").write_bytes(manifest_bytes(status))
    staged_manifest = output / ".latest.json.tmp"
    staged_manifest.write_bytes(manifest_bytes(observation))
    staged_manifest.replace(output / "latest.json")
    return observation


def publish_pi_observation(jpeg, bundle, *, node_id, session_id=None, source, still_profile=None, expected_optics=None,
                           focus_dioptres=None):
    """Publish a complete, verified archive directory or verify an identical existing revision."""
    with TemporaryDirectory(prefix=".wanda-observation-", dir=bundle.parent) as folder:
        staged = Path(folder) / "observation"
        observation = export_pi_observation(jpeg, staged, node_id=node_id, session_id=session_id, source=source,
                                            still_profile=still_profile, expected_optics=expected_optics, focus_dioptres=focus_dioptres)
        revision = sha256((staged / "latest.json").read_bytes()).hexdigest()
        if bundle.exists():
            load_archive(bundle, node_id, revision)
        else:
            for name in (observation["image"]["path"], "status.json", "latest.json", "media", "."):
                sync_path(staged / name)
            staged.rename(bundle)
            sync_path(bundle.parent)
    return observation, revision


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("jpeg", type=Path)
    parser.add_argument("output", type=Path, help="New local bundle directory")
    parser.add_argument("--node-id", required=True)
    parser.add_argument("--session-id")
    parser.add_argument("--source-info", required=True, type=Path, help="Selected provenance and optics JSON")
    args = parser.parse_args()
    try:
        source = load_object(args.source_info.read_bytes(), "Source information")
        observation = export_pi_observation(
            args.jpeg, args.output, node_id=args.node_id, session_id=args.session_id, source=source,
        )
    except (OSError, ValueError, OverflowError, Image.DecompressionBombError) as error:
        parser.exit(1, f"{error}\n")
    print(observation["capture_id"])


if __name__ == "__main__":
    main()
