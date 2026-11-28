"""Export a hash-verified Pi still into a private, offline observation bundle."""

import argparse
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path

from PIL import Image

from camera.pi_still import STILL_PRIVATE_PREFIX, positive_gain, positive_integer
from utils.observation import OBSERVATION_ID, manifest_bytes


UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def load_object(raw, description):
    record = json.loads(raw)
    if not isinstance(record, dict):
        raise ValueError(f"{description} must be a JSON object")
    return record


def select_provenance(source):
    if source.get("kind") == "simulated":
        fixture_id = source.get("fixture_id")
        if not isinstance(fixture_id, str) or not OBSERVATION_ID.fullmatch(fixture_id):
            raise ValueError("A simulated export requires a fixture ID")
        return {"kind": "simulated", "fixture_id": fixture_id}
    if source.get("kind") != "physical":
        raise ValueError("Select physical or simulated provenance")
    fields = ("sensor", "lens", "clock_source")
    if not all(isinstance(source.get(key), str) and source[key].strip() for key in fields):
        raise ValueError("Physical provenance requires the operator's sensor, lens and clock source")
    return {
        "kind": "physical", "identification": "operator-reported",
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


def export_pi_observation(jpeg, output, *, node_id, session_id=None, source):
    """Write one archival observation, with latest.json as the commit marker."""
    for label, key in (("node", node_id), ("session", session_id)):
        if label == "session" and key is None:
            continue
        if not isinstance(key, str) or not OBSERVATION_ID.fullmatch(key):
            raise ValueError(f"Invalid {label} ID")
    provenance = select_provenance(source)
    field_of_view = measured_field_of_view(source)
    mirrored = source.get("mirrored", False)
    if type(mirrored) is not bool:
        raise ValueError("The mirrored field must be a boolean")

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
