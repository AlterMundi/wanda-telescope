"""Summarize local JPEG and rpicam-still metadata pairs from the first-light bench."""

import argparse
from collections import defaultdict
from hashlib import sha256
from io import BytesIO
import json
from math import inf
from pathlib import Path

from PIL import Image


DEFAULT_SHUTTERS_US = (100_000, 1_000_000, 5_000_000, 15_000_000, 30_000_000)


def file_record(path, contents):
    return {"name": path.name, "byte_count": len(contents), "sha256": sha256(contents).hexdigest()}


def validate_region(region):
    if region is not None and (
        not isinstance(region, (tuple, list)) or len(region) != 4 or any(type(value) is not int for value in region)
        or min(region[:2]) < 0 or min(region[2:]) <= 0
    ):
        raise ValueError("Select an integer JPEG region x, y, width, height with positive dimensions")


def jpeg_diagnostics(decoded, region=None):
    """Measure decoded JPEG code values and hash the full stored pixel grid."""
    validate_region(region)
    width, height = decoded.size
    x, y, columns, rows = region if region is not None else (0, 0, width, height)
    if x + columns > width or y + rows > height:
        raise ValueError("The selected JPEG region falls outside the stored pixel grid")
    rgb = decoded if decoded.mode == "RGB" else decoded.convert("RGB")
    digest = sha256(f"RGB {width} {height}\n".encode("ascii"))
    for top in range(0, height, 128):
        digest.update(rgb.crop((0, top, width, min(top + 128, height))).tobytes())
    pixels = rgb if region is None else rgb.crop((x, y, x + columns, y + rows))
    histogram = pixels.convert("L").histogram()
    total = columns * rows
    limits = {name: (percent * total + 99) // 100 for name, percent in (("p01", 1), ("p50", 50), ("p99", 99))}
    quantiles = {}
    cumulative = 0
    for code, count in enumerate(histogram):
        cumulative += count
        for name, target in limits.items():
            if cumulative >= target:
                quantiles.setdefault(name, code)
    return {
        "region_xywh_px": [x, y, columns, rows], "decoded_rgb_sha256": digest.hexdigest(),
        "luminance_quantiles_code": quantiles, "occupied_luminance_codes": sum(count > 0 for count in histogram),
        "zero_luminance_fraction": histogram[0] / total, "max_luminance_fraction": histogram[-1] / total,
    }


def read_pair(directory, requested_us, region=None):
    jpeg_path = directory / f"{requested_us}.jpg"
    metadata_path = directory / f"{requested_us}.json"
    image = None
    metadata_file = None
    controls = {}
    issues = []
    pixels = None

    try:
        jpeg = jpeg_path.read_bytes()
        with Image.open(BytesIO(jpeg), formats=["JPEG"]) as decoded:
            decoded.load()
            width, height = decoded.size
            image = {**file_record(jpeg_path, jpeg), "width_px": width, "height_px": height}
            try:
                pixels = jpeg_diagnostics(decoded, region)
            except ValueError:
                issues.append("jpeg_region_invalid")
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
        "jpeg_diagnostics": pixels,
        "metadata": metadata_file,
        "issues": issues,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("shutter_us", type=int, nargs="*", help="Requested shutters, or use the default bench ladder")
    parser.add_argument("--region", type=int, nargs=4, metavar=("X", "Y", "WIDTH", "HEIGHT"),
                        help="Limit the JPEG luminance diagnostic to a stored-pixel rectangle")
    args = parser.parse_args()
    if not args.directory.is_dir():
        parser.error("directory must be the existing first-light output directory")
    requested = args.shutter_us or DEFAULT_SHUTTERS_US
    if any(value <= 0 for value in requested) or len(set(requested)) != len(requested):
        parser.error("requested shutters must be distinct positive integers")
    try:
        validate_region(args.region)
    except ValueError as error:
        parser.error(str(error))

    frames = [read_pair(args.directory, shutter, args.region) for shutter in requested]
    repeats = defaultdict(list)
    for frame in frames:
        if frame["jpeg_diagnostics"] is not None:
            repeats[frame["jpeg_diagnostics"]["decoded_rgb_sha256"]].append(frame["requested_exposure_us"])
    duplicate_groups = [group for group in repeats.values() if len(group) > 1]
    print(json.dumps({"schema": "wanda.pi-bench-readback/v1", "frames": frames,
                      "duplicate_decoded_frame_groups_us": duplicate_groups}, indent=2, allow_nan=False))
    return int(any(frame["issues"] for frame in frames))


if __name__ == "__main__":
    raise SystemExit(main())
