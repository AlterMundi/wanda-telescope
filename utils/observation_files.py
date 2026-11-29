"""Validate an immutable WANDA selection and its exact archived media."""

from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path

from PIL import Image

from utils.horizon_samples import validate_horizon_samples, validate_zenith_projection
from utils.observation import OBSERVATION_ID, SHA256_HEX


MAX_MANIFEST_BYTES = 16 * 1024


def sync_path(path):
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def read_archive_file(path, limit):
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("Expected a regular archive file at its selected path")
    with path.open("rb") as file:
        size = os.fstat(file.fileno()).st_size
        if size > limit:
            raise ValueError("Archive file exceeds its selected size")
        contents = file.read(size + 1)
    if len(contents) != size:
        raise ValueError("Archive file changed during selection")
    return contents


def validate_archive_manifest(manifest, node_id, revision):
    if sha256(manifest).hexdigest() != revision:
        raise ValueError("Observation manifest does not match the selected revision")
    observation = json.loads(manifest)
    if (
        not isinstance(observation, dict) or observation.get("schema") != "wanda.observation/v1"
        or observation.get("node_id") != node_id or observation.get("state") != "completed"
    ):
        raise ValueError("Expected one completed observation of the selected node")
    capture_id = observation.get("capture_id")
    provenance = observation.get("provenance")
    if (
        not isinstance(capture_id, str) or not OBSERVATION_ID.fullmatch(capture_id)
        or not isinstance(provenance, dict) or provenance.get("kind") not in ("simulated", "physical")
    ):
        raise ValueError("Invalid capture identity or provenance")
    image = observation.get("image")
    if (
        not isinstance(image, dict) or image.get("mime_type") != "image/jpeg"
        or image.get("path") != f"media/{capture_id}.jpg"
        or any(type(image.get(field)) is not int or image[field] <= 0 for field in ("width_px", "height_px", "byte_count"))
    ):
        raise ValueError("Invalid observation JPEG reference")

    orientation = observation.get("orientation")
    if isinstance(orientation, dict) and "horizon_samples" in orientation:
        coverage_digest = provenance.get("coverage_report_sha256")
        if (
            not isinstance(coverage_digest, str) or not SHA256_HEX.fullmatch(coverage_digest)
            or [orientation.get(key) for key in ("pixel_origin", "pixel_x", "pixel_y")] != ["top-left", "right", "down"]
        ):
            raise ValueError("Surveyed horizon geometry needs a pinned survey and stored image coordinates")
        validate_horizon_samples(orientation["horizon_samples"], image["width_px"], image["height_px"])
    if isinstance(orientation, dict) and "zenith_projection" in orientation:
        if "horizon_samples" not in orientation or not all(
            isinstance(provenance.get(key), str) and OBSERVATION_ID.fullmatch(provenance[key])
            for key in ("fixed_pose_id", "optics_setup_id")
        ):
            raise ValueError("A surveyed zenith projection needs its pinned fixed pose and horizon geometry")
        validate_zenith_projection(orientation["zenith_projection"])
    return observation


def validate_archive_jpeg(contents, image):
    if len(contents) != image["byte_count"] or sha256(contents).hexdigest() != image.get("sha256"):
        raise ValueError("Archive JPEG does not match the selected observation")
    with Image.open(BytesIO(contents), formats=["JPEG"]) as decoded:
        decoded.load()
        if decoded.size != (image["width_px"], image["height_px"]):
            raise ValueError("Archive JPEG dimensions do not match the selected observation")


def load_archive(bundle, node_id, revision):
    root = Path(bundle).resolve(strict=True)
    manifest = read_archive_file(root / "latest.json", MAX_MANIFEST_BYTES)
    observation = validate_archive_manifest(manifest, node_id, revision)
    image = observation["image"]
    contents = read_archive_file(root / image["path"], image["byte_count"])
    validate_archive_jpeg(contents, image)
    return manifest, observation, contents
