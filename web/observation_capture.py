"""Persist admission before attempting a remotely requested WANDA still."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
from pathlib import Path
import sqlite3
from uuid import uuid4

from flask import g, request
from PIL import Image

from camera.pi_still import PiStillBusy
from dev_tools.export_pi_observation import export_pi_observation
from utils.observation import CAPTURE_REQUEST_ID, OBSERVATORY_PREFIX, SHA256_HEX
from utils.observation_files import MAX_MANIFEST_BYTES, load_archive, read_archive_file
from web.api_responses import error_response, success_response


CAPTURE_PATH = OBSERVATORY_PREFIX + "/capture"
logger = logging.getLogger(__name__)


class CaptureConflict(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class CaptureJournal:
    """A node-wide admission lock and actor-scoped receipts in private storage."""

    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(mode=0o700, exist_ok=True)
        if self.directory.stat().st_mode & 0o077:
            raise ValueError("The capture journal directory must be private to the service user")
        with closing(sqlite3.connect(self.directory / "requests.sqlite")) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS captures (
                    node TEXT NOT NULL, actor TEXT NOT NULL, request_id TEXT NOT NULL,
                    observed_revision TEXT NOT NULL, token TEXT NOT NULL UNIQUE,
                    result TEXT,
                    PRIMARY KEY (node, actor, request_id)
                )
            """)

    @contextmanager
    def _node_guard(self, node, *, observe=False):
        # A process owns the lock before inserting an admission and until it
        # returns or exits. A local reviewer uses the same persistent inode.
        from fcntl import LOCK_EX, LOCK_NB, LOCK_SH, flock

        filename = "node-" + sha256(node.encode()).hexdigest() + ".lock"
        with (self.directory / filename).open("rb" if observe else "a+b") as handle:
            try:
                flock(handle, (LOCK_SH if observe else LOCK_EX) | LOCK_NB)
            except BlockingIOError:
                yield False
                return
            yield True

    @staticmethod
    def _prior(db, node, actor, request_id, expected):
        prior = db.execute(
            "SELECT observed_revision, result, token FROM captures WHERE node=? AND actor=? AND request_id=?",
            (node, actor, request_id),
        ).fetchone()
        if prior is None:
            return None
        revision, result, token = prior
        if revision != expected:
            raise CaptureConflict("CAPTURE_REQUEST_CONFLICT", "Request ID already used with another revision")
        return token, json.loads(result) if result is not None else None

    def _admit(self, node, actor, request_id, expected, current):
        with closing(sqlite3.connect(self.directory / "requests.sqlite")) as db, db:
            db.execute("BEGIN IMMEDIATE")
            prior = self._prior(db, node, actor, request_id, expected)
            if prior is not None:
                token, result = prior
                return token, result, False
            if expected != current:
                raise CaptureConflict("OBSERVATION_CHANGED", "Read the current observation before requesting a capture")
            if db.execute("SELECT 1 FROM captures WHERE node=? AND result IS NULL LIMIT 1", (node,)).fetchone():
                raise CaptureConflict("CAPTURE_OUTCOME_PENDING", "A node capture still needs a verified outcome")
            token = uuid4().hex
            db.execute(
                "INSERT INTO captures (node, actor, request_id, observed_revision, token) VALUES (?, ?, ?, ?, ?)",
                (node, actor, request_id, expected, token),
            )
            return token, None, True

    def _remember(self, token, receipt):
        with closing(sqlite3.connect(self.directory / "requests.sqlite")) as db, db:
            db.execute("UPDATE captures SET result=? WHERE token=? AND result IS NULL", (json.dumps(receipt), token))
            saved = db.execute("SELECT result FROM captures WHERE token=?", (token,)).fetchone()[0]
        return json.loads(saved)

    def _finish(self, token, bundle, node, request_id):
        manifest = read_archive_file(bundle / "latest.json", MAX_MANIFEST_BYTES)
        revision = sha256(manifest).hexdigest()
        _, observation, _ = load_archive(bundle, node, revision)
        return self._remember(token, {
            "schema": "wanda.capture-receipt/v1", "node_id": node, "request_id": request_id,
            "state": "completed", "capture_id": observation["capture_id"], "observation_revision": revision,
        })

    def capture(self, node, actor, request_id, expected, current, recorder):
        with self._node_guard(node) as acquired:
            if acquired:
                return self._capture_guarded(node, actor, request_id, expected, current, recorder)
            with closing(sqlite3.connect(self.directory / "requests.sqlite")) as db:
                prior = self._prior(db, node, actor, request_id, expected)
            if prior is None:
                raise CaptureConflict("CAPTURE_OUTCOME_PENDING", "A node capture is still in progress")
            if prior[1] is None:
                raise CaptureConflict("CAPTURE_OUTCOME_UNCERTAIN", "The admitted capture needs outcome verification")
            return prior[1], False

    def _capture_guarded(self, node, actor, request_id, expected, current, recorder):
        token, previous, created = self._admit(node, actor, request_id, expected, current)
        if previous is not None:
            return previous, False

        workspace = self.directory / token
        try:
            if created:
                workspace.mkdir(mode=0o700)
                try:
                    recorder(workspace, node)
                except PiStillBusy:
                    return self._remember(token, {"state": "camera_busy"}), created
            return self._finish(token, workspace / "observation", node, request_id), created
        except FileNotFoundError:
            if created:
                logger.exception("An admitted capture did not produce a complete observation")
        except Exception:
            logger.exception("An admitted capture has no verified outcome")
        raise CaptureConflict("CAPTURE_OUTCOME_UNCERTAIN", "The admitted capture needs outcome verification")

    def capture_status(self, node, actor, request_id, expected):
        """Observe one admitted request without replaying it or reconciling an outcome."""
        database = (self.directory / "requests.sqlite").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(database, uri=True)) as db:
            prior = self._prior(db, node, actor, request_id, expected)
            if prior is None:
                return None
            _, receipt = prior
            if receipt is None:
                with self._node_guard(node, observe=True) as idle:
                    _, receipt = self._prior(db, node, actor, request_id, expected)
                pending_state = "outcome_uncertain" if idle else "in_progress"
        status = {
            "schema": "wanda.capture-status/v1", "node_id": node, "request_id": request_id,
            "observed_revision": expected, "state": pending_state if receipt is None else receipt["state"],
        }
        if receipt is not None and receipt["state"] == "completed":
            status["receipt"] = receipt
        return status

    def pending(self, node):
        with closing(sqlite3.connect(self.directory / "requests.sqlite")) as db:
            records = db.execute(
                "SELECT token, request_id, observed_revision FROM captures WHERE node=? AND result IS NULL",
                (node,),
            ).fetchall()
        return [
            {"token": token, "request_id": request_id, "observed_revision": revision}
            for token, request_id, revision in records
        ]

    def review_local(self, node, token, *, close_note=None):
        """Recover a complete bundle or record a deliberate local close."""
        if close_note is not None and (not close_note.strip() or len(close_note) > 512):
            raise ValueError("Closing requires a review note of 1–512 characters")
        with self._node_guard(node) as acquired:
            if not acquired:
                raise CaptureConflict("CAPTURE_WORKER_ACTIVE", "The capture worker is still active")
            with closing(sqlite3.connect(self.directory / "requests.sqlite")) as db:
                row = db.execute(
                    "SELECT request_id, result FROM captures WHERE node=? AND token=?",
                    (node, token),
                ).fetchone()
            if row is None:
                raise CaptureConflict("CAPTURE_NOT_FOUND", "No capture matches the selected node and token")
            request_id, outcome = row
            if outcome is not None:
                return json.loads(outcome)
            try:
                return self._finish(token, self.directory / token / "observation", node, request_id)
            except (OSError, ValueError, Image.DecompressionBombError) as error:
                if close_note is None:
                    raise CaptureConflict("CAPTURE_OUTCOME_UNCERTAIN", str(error)) from error
                return self._remember(token, {
                    "schema": "wanda.capture-review/v1", "node_id": node, "request_id": request_id,
                    "state": "closed_unverified", "review_note": close_note.strip(),
                    "reviewed_at_utc": datetime.now(timezone.utc).isoformat(),
                })


def pi_still_recorder(camera, source):
    """Adapt the owning Pi camera instance to the protected command service."""
    def record(workspace, node_id):
        image = workspace / "capture.jpg"
        if not camera.capture_file_once(str(image)):
            raise OSError("The node did not record a still")
        bundle = workspace / "observation"
        export_pi_observation(image, bundle, node_id=node_id, source=source)

    return record


def register_capture_command(app, node_id, revision, journal, recorder):
    @app.get(CAPTURE_PATH)
    def capture_status():
        request_id = request.args.get("request_id", "")
        expected = request.args.get("observed_revision", "")
        if (
            set(request.args) != {"request_id", "observed_revision"}
            or any(len(request.args.getlist(key)) != 1 for key in request.args)
            or not CAPTURE_REQUEST_ID.fullmatch(request_id) or not SHA256_HEX.fullmatch(expected)
        ):
            return error_response(code="BAD_CAPTURE_REQUEST", message="Expected a request ID and its observation revision")
        try:
            status = journal.capture_status(node_id, g.observation_actor, request_id, expected)
        except CaptureConflict as error:
            return error_response(code=error.code, message=str(error), http_status=409)
        except (sqlite3.Error, OSError):
            return error_response(code="CAPTURE_JOURNAL_UNAVAILABLE", message="Capture status unavailable", http_status=503)
        if status is None:
            return error_response(code="CAPTURE_NOT_FOUND", message="No admitted capture matches this request", http_status=404)
        return success_response(status, message="Capture status retrieved")

    @app.post(CAPTURE_PATH)
    def capture_command():
        payload = request.get_json(silent=True)
        fields = {"node_id", "request_id", "observed_revision"}
        if (
            not isinstance(payload, dict) or set(payload) != fields or payload["node_id"] != node_id
            or not isinstance(payload["request_id"], str) or not CAPTURE_REQUEST_ID.fullmatch(payload["request_id"])
            or not isinstance(payload["observed_revision"], str) or not SHA256_HEX.fullmatch(payload["observed_revision"])
        ):
            return error_response(code="BAD_CAPTURE_REQUEST", message="Expected a node, request ID and observation revision")
        try:
            receipt, created = journal.capture(
                node_id, g.observation_actor, payload["request_id"], payload["observed_revision"], revision, recorder,
            )
        except CaptureConflict as error:
            return error_response(code=error.code, message=str(error), http_status=409)
        except sqlite3.Error:
            return error_response(code="CAPTURE_JOURNAL_UNAVAILABLE", message="Capture admission unavailable", http_status=503)
        if receipt["state"] == "camera_busy":
            return error_response(code="CAPTURE_CAMERA_BUSY", message="The local camera is busy; this request did not capture", http_status=409)
        if receipt["state"] == "closed_unverified":
            return error_response(code="CAPTURE_CLOSED_UNVERIFIED", message="A local review closed the request without a verified observation", http_status=409)
        return success_response(receipt, http_status=201 if created else 200)
