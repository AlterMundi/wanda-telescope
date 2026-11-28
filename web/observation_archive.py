"""Serve a selected WANDA observation snapshot through an existing node grant."""

from io import BytesIO
import logging
import sqlite3
from threading import Lock

from flask import Flask, Response, send_file
from PIL import Image

from utils.observation import OBSERVATION_ID, OBSERVATORY_PREFIX, SHA256_HEX
from utils.observation_files import load_archive
from web.api_responses import error_response, success_response
from web.observation_access import protect_observations
from web.observation_capture import CAPTURE_PATH, CaptureJournal, register_capture_command


logger = logging.getLogger(__name__)


class ArchiveSelectionUnavailable(Exception):
    """The current journal selection could not be read and verified."""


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
    base = (revision, *load_archive(bundle, node_id, revision))
    provenance = base[2]["provenance"]["kind"]
    snapshot_lock = Lock()
    cached_selection = None
    cached_snapshot = base

    def snapshot():
        nonlocal cached_selection, cached_snapshot
        if journal is None:
            return base
        try:
            with snapshot_lock:
                selected = journal.selected_archive(node_id)
                if selected is None:
                    cached_selection, cached_snapshot = None, base
                elif selected != cached_selection:
                    location, selected_revision = selected
                    manifest, observation, contents = load_archive(location, node_id, selected_revision)
                    if observation["provenance"]["kind"] != provenance:
                        raise ValueError("Selected capture provenance differs from the startup archive")
                    cached_selection = selected
                    cached_snapshot = selected_revision, manifest, observation, contents
                return cached_snapshot
        except (OSError, ValueError, sqlite3.Error, Image.DecompressionBombError) as error:
            logger.warning("Observation selection could not be loaded for node %s: %s", node_id, error)
            raise ArchiveSelectionUnavailable from error

    app = Flask(__name__, static_folder=None)
    capture_scope = {CAPTURE_PATH: "capture"} if journal is not None else {}
    protect_observations(app, node_id, capture_scope, authorize, read_operations=capture_scope)
    if journal is not None:
        register_capture_command(app, node_id, revision, journal, recorder)

    @app.errorhandler(ArchiveSelectionUnavailable)
    def unavailable(_error):
        return error_response(code="OBSERVATION_SELECTION_UNAVAILABLE", message="Selected observation unavailable", http_status=503)

    @app.get(OBSERVATORY_PREFIX + "/status")
    def archive_status():
        selected_revision, _, observation, _ = snapshot()
        return success_response({
            "schema": "wanda.node-status/v1",
            "node_id": node_id, "latest_capture_id": observation["capture_id"],
            "observation_revision": selected_revision, "camera_ready": False, "availability": "archived",
            "mode": "fixture" if provenance == "simulated" else "recorded",
            "session": {
                "id": observation.get("session_id"), "state": "unknown",
                "completed_images": None, "total_images": None,
            },
        })

    @app.get(OBSERVATORY_PREFIX + "/latest")
    def archive_latest():
        return success_response(snapshot()[2])

    @app.get(OBSERVATORY_PREFIX + "/latest.json")
    def archive_manifest():
        return Response(snapshot()[1], mimetype="application/json")

    @app.get(OBSERVATORY_PREFIX + "/media/<name>")
    def archive_media(name):
        _, _, observation, contents = snapshot()
        image = observation["image"]
        if image["path"] != "media/" + name:
            return error_response(code="UNKNOWN_MEDIA", message="Unknown observation image", http_status=404)
        return send_file(BytesIO(contents), mimetype="image/jpeg", conditional=True, etag=image["sha256"])

    return app
