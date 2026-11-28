"""Same-request Pi still readback and local evidence storage."""

from datetime import datetime, timezone
from hashlib import sha256
import json
import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import cv2


STILL_PRIVATE_PREFIX = ".wanda-frame-"


class PiStillBusy(Exception):
    """The local camera refused a still before starting a capture request."""


def read_completed_frame(camera):
    request = camera.capture_request(flush=True)
    try:
        received = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        return request.make_array("main"), request.get_metadata(), received
    finally:
        request.release()


def positive_integer(value):
    return value if type(value) is int and value > 0 else None


def positive_gain(value):
    return value if type(value) in (int, float) and 0 < value < math.inf else None


def save_still_evidence(filename, frame, metadata, received_at, requested):
    """Publish the evidence record last and bind it to the stored image bytes."""
    destination = Path(filename)
    encoded, buffer = cv2.imencode(destination.suffix, frame)
    if not encoded:
        raise OSError("Could not encode the captured frame")

    image = buffer.tobytes()
    height, width = frame.shape[:2]
    record = {
        "schema": "wanda.pi-still-evidence/v1",
        "frame_received_at_utc": received_at,
        "sensor_timestamp_ns": positive_integer(metadata.get("SensorTimestamp")),
        "frame_wall_clock_ns": positive_integer(metadata.get("FrameWallClock")),
        "exposure_us": positive_integer(metadata.get("ExposureTime")),
        "analogue_gain": positive_gain(metadata.get("AnalogueGain")),
        "frame_duration_us": positive_integer(metadata.get("FrameDuration")),
        "requested": requested,
        "image": {
            "name": destination.name, "width_px": width, "height_px": height,
            "byte_count": len(image), "sha256": sha256(image).hexdigest(),
        },
    }
    evidence_path = destination.with_name(f"{STILL_PRIVATE_PREFIX}{destination.name}.json")
    with TemporaryDirectory(prefix=STILL_PRIVATE_PREFIX, dir=destination.parent) as directory:
        staged_image = Path(directory) / destination.name
        staged_image.write_bytes(image)
        staged_record = Path(directory) / "evidence.json"
        staged_record.write_text(json.dumps(record, indent=2, allow_nan=False) + "\n")
        staged_record.chmod(0o600)
        evidence_path.unlink(missing_ok=True)
        os.replace(staged_image, destination)
        os.replace(staged_record, evidence_path)
