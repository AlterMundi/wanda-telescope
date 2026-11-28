"""Serve a selected WANDA observation snapshot through an existing node grant."""

from io import BytesIO

from flask import Flask, Response, send_file

from utils.observation import OBSERVATION_ID, OBSERVATORY_PREFIX, SHA256_HEX
from utils.observation_files import load_archive
from web.api_responses import error_response, success_response
from web.observation_access import protect_observations
from web.observation_capture import CAPTURE_PATH, CaptureJournal, register_capture_command


def create_archive_app(bundle, *, node_id, revision, authorize, journal=None, recorder=None):
    """Serve one operator-pinned archive, optionally accepting named capture commands."""
    if (
        not isinstance(node_id, str) or not OBSERVATION_ID.fullmatch(node_id)
        or not isinstance(revision, str) or not SHA256_HEX.fullmatch(revision)
        or not callable(authorize)
    ):
        raise ValueError("A pinned revision, node ID and server-side authorizer are required")
    if (journal is not None or recorder is not None) and (
        not isinstance(journal, CaptureJournal) or not callable(recorder)
    ):
        raise ValueError("Protected capture requires a journal and recorder together")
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
    capture_scope = {CAPTURE_PATH: "capture"} if journal is not None else {}
    protect_observations(app, node_id, capture_scope, authorize, read_operations=capture_scope)
    if journal is not None:
        register_capture_command(app, node_id, revision, journal, recorder)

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
