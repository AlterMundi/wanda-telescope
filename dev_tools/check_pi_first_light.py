"""Summarize local JPEG and rpicam-still metadata pairs from the first-light bench."""

import argparse
from hashlib import sha256
from io import BytesIO
import json
from math import inf
from pathlib import Path

from PIL import Image


DEFAULT_SHUTTERS_US = (100_000, 1_000_000, 5_000_000, 15_000_000, 30_000_000)


def file_record(path, contents):
    return {"name": path.name, "byte_count": len(contents), "sha256": sha256(contents).hexdigest()}


def read_pair(directory, requested_us):
    jpeg_path = directory / f"{requested_us}.jpg"
    metadata_path = directory / f"{requested_us}.json"
    image = None
    metadata_file = None
    controls = {}
    issues = []

    try:
        jpeg = jpeg_path.read_bytes()
        with Image.open(BytesIO(jpeg), formats=["JPEG"]) as decoded:
            decoded.load()
            width, height = decoded.size
        image = {**file_record(jpeg_path, jpeg), "width_px": width, "height_px": height}
    except FileNotFoundError:
        issues.append("jpeg_missing")
    except (OSError, ValueError, Image.DecompressionBombError):
        issues.append("jpeg_invalid")

    try:
        metadata = metadata_path.read_bytes()
        record = json.loads(metadata)
        if not isinstance(record, dict):
            raise ValueError("Expected one still metadata object")
        controls = record
        metadata_file = file_record(metadata_path, metadata)
    except FileNotFoundError:
        issues.append("metadata_missing")
    except (OSError, ValueError):
        issues.append("metadata_invalid")

    exposure = controls.get("ExposureTime")
    gain = controls.get("AnalogueGain")
    if type(exposure) is not int or exposure <= 0:
        exposure = None
    if type(gain) not in (int, float) or not 0 < gain < inf:
        gain = None
    if metadata_file is not None:
        if exposure is None:
            issues.append("exposure_readback_missing_or_invalid")
        if gain is None:
            issues.append("gain_readback_missing_or_invalid")

    # This comparison is only a bench diagnostic. Confirm repeats in the selected sensor mode.
    tolerance_us = max(1_000, requested_us // 100)
    delta_us = exposure - requested_us if exposure is not None else None
    return {
        "requested_exposure_us": requested_us,
        "exposure_us": exposure,
        "analogue_gain": gain,
        "delta_us": delta_us,
        "tolerance_us": tolerance_us,
        "within_tolerance": None if delta_us is None else abs(delta_us) <= tolerance_us,
        "image": image,
        "metadata": metadata_file,
        "issues": issues,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("shutter_us", type=int, nargs="*", help="Requested shutters, or use the default bench ladder")
    args = parser.parse_args()
    if not args.directory.is_dir():
        parser.error("directory must be the existing first-light output directory")
    requested = args.shutter_us or DEFAULT_SHUTTERS_US
    if any(value <= 0 for value in requested) or len(set(requested)) != len(requested):
        parser.error("requested shutters must be distinct positive integers")

    frames = [read_pair(args.directory, shutter) for shutter in requested]
    print(json.dumps({"schema": "wanda.pi-bench-readback/v1", "frames": frames}, indent=2, allow_nan=False))
    return int(any(frame["issues"] for frame in frames))


if __name__ == "__main__":
    raise SystemExit(main())
