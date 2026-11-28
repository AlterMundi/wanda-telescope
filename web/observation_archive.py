"""Serve a selected WANDA observation snapshot through an existing node grant."""

from hashlib import sha256
from io import BytesIO
import json
from os import fstat
from pathlib import Path

from flask import Flask, Response, send_file
from PIL import Image

from utils.observation import OBSERVATION_ID, OBSERVATORY_PREFIX, SHA256_HEX
from web.api_responses import error_response, success_response
from web.observation_access import protect_observations


MAX_MANIFEST_BYTES = 16 * 1024


def read_archive_file(path, limit):
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("Expected a regular archive file at its selected path")
    with path.open("rb") as file:
        size = fstat(file.fileno()).st_size
        if size > limit:
            raise ValueError("Archive file exceeds its selected size")
        contents = file.read(size + 1)
    if len(contents) != size:
        raise ValueError("Archive file changed during selection")
    return contents


def load_archive(bundle, node_id, revision):
    root = Path(bundle).resolve(strict=True)
    manifest = read_archive_file(root / "latest.json", MAX_MANIFEST_BYTES)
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

    contents = read_archive_file(root / image["path"], image["byte_count"])
    if len(contents) != image["byte_count"] or sha256(contents).hexdigest() != image.get("sha256"):
        raise ValueError("Archive JPEG does not match the selected observation")
    with Image.open(BytesIO(contents), formats=["JPEG"]) as decoded:
        decoded.load()
        if decoded.size != (image["width_px"], image["height_px"]):
            raise ValueError("Archive JPEG dimensions do not match the selected observation")
    return manifest, observation, contents


def create_archive_app(bundle, *, node_id, revision, authorize):
    """Create a dedicated, read-only app for one operator-pinned archive."""
    if (
        not isinstance(node_id, str) or not OBSERVATION_ID.fullmatch(node_id)
        or not isinstance(revision, str) or not SHA256_HEX.fullmatch(revision)
        or not callable(authorize)
    ):
        raise ValueError("A pinned revision, node ID and server-side authorizer are required")
    manifest, observation, contents = load_archive(bundle, node_id, revision)
    image = observation["image"]
    provenance = observation["provenance"]["kind"]
    status = {
        "schema": "wanda.node-status/v1",
        "node_id": node_id, "latest_capture_id": observation["capture_id"],
        "observation_revision": revision, "camera_ready": False, "availability": "archived",
        "mode": "fixture" if provenance == "simulated" else "recorded",
        "session": {
            "id": observation.get("session_id"), "state": "unknown",
            "completed_images": None, "total_images": None,
        },
    }

    app = Flask(__name__, static_folder=None)
    protect_observations(app, node_id, {}, authorize)

    @app.get(OBSERVATORY_PREFIX + "/status")
    def archive_status():
        return success_response(status)

    @app.get(OBSERVATORY_PREFIX + "/latest")
    def archive_latest():
        return success_response(observation)

    @app.get(OBSERVATORY_PREFIX + "/latest.json")
    def archive_manifest():
        return Response(manifest, mimetype="application/json")

    @app.get(OBSERVATORY_PREFIX + "/media/<name>")
    def archive_media(name):
        if image["path"] != "media/" + name:
            return error_response(code="UNKNOWN_MEDIA", message="Unknown observation image", http_status=404)
        return send_file(BytesIO(contents), mimetype="image/jpeg", conditional=True, etag=image["sha256"])

    return app
