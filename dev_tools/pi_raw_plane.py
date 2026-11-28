"""Read a private Pi DNG bound to a selected WANDA observation."""

from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import numpy as np

from camera.pi_still import STILL_PRIVATE_PREFIX
from dev_tools.export_pi_observation import load_object, select_times
from utils.observation import SHA256_HEX
from utils.observation_files import MAX_MANIFEST_BYTES, read_archive_file


MAX_DNG_BYTES = 256 * 1024 * 1024


@dataclass
class BayerPlane:
    pixels: np.ndarray
    channels: np.ndarray
    pattern: str
    black: np.ndarray
    white: np.ndarray
    green: np.ndarray
    origin: tuple[int, int]

    def patch(self, x0, x1, y0, y1):
        raw = self.pixels[y0:y1, x0:x1]
        channels = self.channels[np.arange(y0, y1)[:, None] % 2, np.arange(x0, x1)[None, :] % 2]
        span = self.white[channels] - self.black[channels]
        excess = raw - self.black[channels]
        # Equalize ADC ranges without applying white balance or demosaicing.
        levels = excess * min((self.white - self.black)[self.green]) / span
        return levels, excess >= 0.98 * span, self.green[channels]


def unpack_bayer(contents):
    try:
        import rawpy
    except ImportError as error:
        raise ValueError("Install the optional rawpy package to analyze Pi DNG files") from error

    try:
        with rawpy.imread(BytesIO(contents)) as raw:
            pixels = raw.raw_image_visible
            pattern = raw.raw_pattern
            if pixels.ndim != 2 or pattern is None or pattern.shape != (2, 2):
                raise ValueError("Expected a flat 2×2 Bayer DNG")
            left, top = raw.sizes.left_margin, raw.sizes.top_margin
            channels = np.roll(pattern, shift=(-top, -left), axis=(0, 1))
            colors = raw.color_desc
            if np.max(channels) >= len(colors):
                raise ValueError("The DNG Bayer color indices are invalid")
            visible_pattern = bytes(colors[index] for index in channels.flat).decode("ascii")
            if sorted(visible_pattern) != list("BGGR"):
                raise ValueError("Expected red, green, green and blue sites in the Bayer DNG")
            black = np.asarray(raw.black_level_per_channel, dtype=np.float64)
            channel_white = raw.camera_white_level_per_channel or [0] * len(black)
            white = np.asarray([limit or raw.white_level for limit in channel_white], dtype=np.float64)
            if np.max(channels) >= min(black.size, white.size) or np.any(white[channels] <= black[channels]):
                raise ValueError("The DNG has invalid black or saturation levels")
            green_channels = [index for index in np.unique(channels) if colors[index] == ord("G")]
            green = np.isin(np.arange(black.size), green_channels)
            return BayerPlane(pixels.copy(), channels, visible_pattern, black, white, green, (left, top))
    except rawpy.LibRawError as error:
        raise ValueError(f"Could not decode the selected Pi DNG: {error}") from error


def load_pi_raw(evidence_path, observation):
    evidence_path = evidence_path.resolve(strict=True)
    evidence = read_archive_file(evidence_path, MAX_MANIFEST_BYTES)
    evidence_sha = sha256(evidence).hexdigest()
    if observation["provenance"].get("source_record_sha256") != evidence_sha:
        raise ValueError("Pi evidence does not match the selected observation revision")
    record = load_object(evidence, "Pi frame evidence")
    if record.get("schema") != "wanda.pi-still-evidence/v1":
        raise ValueError("Unsupported Pi frame evidence schema")
    if (observation["started_at_utc"], observation["completed_at_utc"]) != select_times(record) or any(
        observation.get(field) != record.get(field) for field in ("exposure_us", "analogue_gain")
    ):
        raise ValueError("Pi evidence times or controls do not match the selected observation")
    jpeg = record.get("image")
    if not isinstance(jpeg, dict) or any(
        jpeg.get(key) != observation["image"][key] for key in ("sha256", "byte_count", "width_px", "height_px")
    ):
        raise ValueError("Pi evidence JPEG does not match the selected observation")
    name = jpeg.get("name")
    if not isinstance(name, str) or not name or Path(name).name != name:
        raise ValueError("Pi evidence has an invalid JPEG name")
    local_name = f"{STILL_PRIVATE_PREFIX}{name}.dng"
    raw = record.get("raw")
    if not isinstance(raw, dict) or raw.get("name") != local_name or raw.get("format") != "dng":
        raise ValueError("The Pi evidence does not record a same-request DNG")
    size, digest = raw.get("byte_count"), raw.get("sha256")
    if type(size) is not int or not 0 < size <= MAX_DNG_BYTES or not isinstance(digest, str) or not SHA256_HEX.fullmatch(digest):
        raise ValueError("The Pi evidence has an invalid DNG size or SHA-256")
    contents = read_archive_file(evidence_path.with_name(local_name), size)
    if len(contents) != size or sha256(contents).hexdigest() != digest:
        raise ValueError("DNG bytes do not match the selected Pi evidence")
    plane = unpack_bayer(contents)
    return plane, {
        "evidence_sha256": evidence_sha, "sha256": digest,
        "size_px": list(reversed(plane.pixels.shape)),
        "active_origin_xy": list(plane.origin), "bayer_pattern": plane.pattern,
    }
