"""Same-request Pi still readback and local evidence storage."""

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import file_digest, sha256
import json
import math
import os
from pathlib import Path
import re
from struct import error as StructError, pack, unpack
from tempfile import TemporaryDirectory

import cv2


STILL_PRIVATE_PREFIX = ".wanda-frame-"


class PiStillBusy(Exception):
    """The local camera refused a still before starting a capture request."""


class PiStillModeMismatch(ValueError):
    """The Pi could not deliver the exact selected sensor sampling."""


class PiStillOpticsMismatch(ValueError):
    """The saved still differs from the startup observation's optical profile."""


class PiStillProfileMismatch(ValueError):
    """The configured controls or the saved frame fell outside the selected profile."""

    def __init__(self, stage, message):
        super().__init__(message)
        self.stage = stage


@dataclass(frozen=True)
class PiStillProfile:
    exposure_us: int
    analogue_gain: float
    exposure_tolerance_us: int
    analogue_gain_tolerance: float

    def __post_init__(self):
        if (
            positive_integer(self.exposure_us) is None or positive_gain(self.analogue_gain) is None
            or type(self.exposure_tolerance_us) is not int
            or not 0 <= self.exposure_tolerance_us < self.exposure_us
            or type(self.analogue_gain_tolerance) not in (int, float)
            or not 0 <= self.analogue_gain_tolerance < self.analogue_gain
        ):
            raise ValueError("Capture profile requires positive controls and nonnegative tolerances smaller than their targets")

    def matches(self, exposure_us, analogue_gain):
        return (
            positive_integer(exposure_us) is not None and positive_gain(analogue_gain) is not None
            and abs(exposure_us - self.exposure_us) <= self.exposure_tolerance_us
            and self.analogue_gain - self.analogue_gain_tolerance <= analogue_gain
            <= self.analogue_gain + self.analogue_gain_tolerance
        )

    def requested_controls(self):
        return {"exposure_mode": "manual", **asdict(self)}

    def accepts_controls(self, controls):
        return controls.get("AeEnable") is False and self.matches(
            controls.get("ExposureTime"), controls.get("AnalogueGain")
        )


def parse_still_mode(value):
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,5}:[1-9][0-9]{0,5}:[1-9][0-9]?", value):
        raise ValueError("WANDA_PI_STILL_MODE must be WIDTH:HEIGHT:BIT_DEPTH with positive integers")
    return tuple(map(int, value.split(":")))


def read_completed_frame(camera, raw_output=None, *, flush=True):
    request = camera.capture_request(flush=flush)
    try:
        received = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        frame = request.make_array("main")
        metadata = request.get_metadata()
        if raw_output is not None:
            request.save_dng(str(raw_output))
        return frame, metadata, received, getattr(request, "config", None)
    finally:
        request.release()


def positive_integer(value):
    return value if type(value) is int and value > 0 else None


def positive_gain(value):
    return value if type(value) in (int, float) and 0 < value < math.inf else None


def lens_position_dioptres(value):
    return value if type(value) in (int, float) and -math.inf < value < math.inf else None


def select_focus_dioptres(value):
    if lens_position_dioptres(value) is not None:
        try:
            # libcamera transports LensPosition as a float32.
            selected, = unpack("=f", pack("=f", value))
            if lens_position_dioptres(selected) is not None:
                return selected
        except (OverflowError, StructError):
            pass
    raise ValueError("Select a finite lens position in the libcamera float range")


def control_range(limits, *, allow_signed=False):
    """Read Picamera2's (min, max, default) or older control ranges."""
    if isinstance(limits, (tuple, list)) and len(limits) >= 2:
        lower, upper = limits[:2]
    else:
        lower, upper = getattr(limits, "min", None), getattr(limits, "max", None)
    valid = lens_position_dioptres if allow_signed else positive_gain
    if valid(lower) is not None and valid(upper) is not None and lower <= upper:
        return lower, upper
    return None


def pixel_vector(values, length, *, offset_count=0):
    if not isinstance(values, (tuple, list)) or len(values) != length:
        return None
    if any(type(value) is not int or value < (0 if i < offset_count else 1) for i, value in enumerate(values)):
        return None
    return list(values)


def configured_still_mode(configuration):
    sensor = configuration.get("sensor") if isinstance(configuration, dict) else None
    if not isinstance(sensor, dict):
        return None
    size = pixel_vector(sensor.get("output_size"), 2)
    depth = positive_integer(sensor.get("bit_depth"))
    return (*size, depth) if size is not None and depth is not None else None


def still_imaging(sensor_model, configuration, metadata):
    """Record configured sensor sampling and the completed frame's actual crop."""
    config = configuration if isinstance(configuration, dict) else {}
    sensor = config.get("sensor")
    sensor = sensor if isinstance(sensor, dict) else {}
    transform = config.get("transform")
    flips = {name: getattr(transform, name, None) for name in ("hflip", "vflip", "transpose")}
    crop = metadata.get("ScalerCrop")
    if crop is not None and not isinstance(crop, (tuple, list)):
        crop = [getattr(crop, name, None) for name in ("x", "y", "width", "height")]
    return {
        "sensor_model": sensor_model.casefold() if sensor_model else None,
        "sensor_output_size_px": pixel_vector(sensor.get("output_size"), 2),
        "sensor_bit_depth": positive_integer(sensor.get("bit_depth")),
        "scaler_crop_px": pixel_vector(crop, 4, offset_count=2),
        "transform": flips if all(type(value) is bool for value in flips.values()) else None,
    }


def save_still_evidence(filename, frame, metadata, received_at, requested, *, raw_dng=None, earliest_start_utc_ns=None,
                        imaging=None, requested_focus_dioptres=None):
    """Publish the evidence record last, bound to the JPEG and optional staged DNG."""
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
    if earliest_start_utc_ns is not None:
        record["raspberry_pi_timing"] = {
            "frame_wall_clock_reference": "first-pixel-readout", "earliest_start_utc_ns": earliest_start_utc_ns,
        }
    if imaging is not None:
        record["pi_imaging"] = imaging
    lens_position = lens_position_dioptres(metadata.get("LensPosition"))
    if lens_position is not None:
        record["lens_position_dioptres"] = lens_position
    if requested_focus_dioptres is not None:
        record["requested_lens_position_dioptres"] = requested_focus_dioptres
    evidence_path = destination.with_name(f"{STILL_PRIVATE_PREFIX}{destination.name}.json")
    raw_path = evidence_path.with_suffix(".dng")
    if raw_dng is not None:
        with raw_dng.open("rb") as staged_raw:
            raw_size = os.fstat(staged_raw.fileno()).st_size
            if staged_raw.read(4) not in (b"II*\x00", b"MM\x00*") or raw_size <= 8:
                raise OSError("Picamera2 did not save a DNG with a valid TIFF header")
            staged_raw.seek(0)
            record["raw"] = {
                "name": raw_path.name, "format": "dng",
                "sha256": file_digest(staged_raw, "sha256").hexdigest(),
                "byte_count": raw_size,
            }
        raw_dng.chmod(0o600)

    with TemporaryDirectory(prefix=STILL_PRIVATE_PREFIX, dir=destination.parent) as directory:
        staged_image = Path(directory) / destination.name
        staged_image.write_bytes(image)
        staged_record = Path(directory) / "evidence.json"
        staged_record.write_text(json.dumps(record, indent=2, allow_nan=False) + "\n")
        staged_record.chmod(0o600)
        evidence_path.unlink(missing_ok=True)
        if raw_dng is None:
            raw_path.unlink(missing_ok=True)
        else:
            os.replace(raw_dng, raw_path)
        try:
            os.replace(staged_image, destination)
            os.replace(staged_record, evidence_path)
        except OSError:
            if raw_dng is not None:
                raw_path.unlink(missing_ok=True)
            raise
