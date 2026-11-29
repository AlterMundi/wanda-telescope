"""Persist admission before attempting a remotely requested WANDA still."""

from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
from pathlib import Path
import re
import sqlite3
from stat import S_ISDIR
from uuid import uuid4

from flask import g, request
from PIL import Image

from camera.pi_still import STILL_PRIVATE_PREFIX, PiStillBusy, PiStillOpticsMismatch, PiStillProfile, PiStillProfileMismatch
from dev_tools.export_pi_observation import load_object, publish_pi_observation
from utils.observation import CAPTURE_REQUEST_ID, OBSERVATORY_PREFIX, SHA256_HEX, manifest_bytes
from utils.observation_files import MAX_MANIFEST_BYTES, load_archive, read_archive_file, sync_path
from web.api_responses import error_response, success_response


CAPTURE_PATH = OBSERVATORY_PREFIX + "/capture"
CAPTURE_AVAILABILITY_PATH = CAPTURE_PATH + "/availability"
WORKSPACE_TOKEN = re.compile(r"[a-f0-9]{32}")
CAPTURE_REFUSALS = {
    "camera_busy": ("CAPTURE_CAMERA_BUSY", "The local camera is busy; this request did not capture"),
    "closed_unverified": ("CAPTURE_CLOSED_UNVERIFIED", "A local review closed the request without a verified observation"),
    "profile_unavailable": ("CAPTURE_PROFILE_UNAVAILABLE", "The selected camera mode could not apply the capture profile"),
    "profile_readback_failed": ("CAPTURE_PROFILE_READBACK_FAILED", "The still did not verify the selected exposure and gain"),
    "optics_readback_failed": ("CAPTURE_OPTICS_READBACK_FAILED", "The saved still did not match the selected imaging profile"),
}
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
        self.check_location(self.directory)
        with closing(sqlite3.connect(self.directory / "requests.sqlite")) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS captures (
                    node TEXT NOT NULL, actor TEXT NOT NULL, request_id TEXT NOT NULL,
                    observed_revision TEXT NOT NULL, token TEXT NOT NULL UNIQUE,
                    result TEXT,
                    PRIMARY KEY (node, actor, request_id)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS selected_observations (
                    node TEXT PRIMARY KEY, token TEXT NOT NULL, revision TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS capture_policies (
                    token TEXT PRIMARY KEY, policy BLOB NOT NULL
                )
            """)

    @staticmethod
    def check_location(directory):
        path = Path(directory).resolve()
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            if not path.parent.is_dir():
                raise ValueError("The capture journal needs an existing parent directory") from None
            return
        if not S_ISDIR(mode) or mode & 0o077:
            raise ValueError("The capture journal directory must be private to the service user")

    def _read_db(self):
        database = (self.directory / "requests.sqlite").as_uri() + "?mode=ro"
        return closing(sqlite3.connect(database, uri=True))

    @staticmethod
    def _selected(db, node):
        return db.execute("SELECT token, revision FROM selected_observations WHERE node=?", (node,)).fetchone()

    def _bundle(self, token):
        if not isinstance(token, str) or not WORKSPACE_TOKEN.fullmatch(token):
            raise ValueError("Invalid capture workspace identity")
        return self.directory / token / "observation"

    def selected_archive(self, node):
        with self._read_db() as db:
            picked = self._selected(db, node)
        if picked is None:
            return None
        token, revision = picked
        return self._bundle(token), revision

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

    def _admit(self, node, actor, request_id, expected, current, policy):
        with closing(sqlite3.connect(self.directory / "requests.sqlite")) as db, db:
            db.execute("BEGIN IMMEDIATE")
            prior = self._prior(db, node, actor, request_id, expected)
            if prior is not None:
                token, result = prior
                return token, result, False
            selected = self._selected(db, node)
            if expected != (selected[1] if selected is not None else current):
                raise CaptureConflict("OBSERVATION_CHANGED", "Read the current observation before requesting a capture")
            if db.execute("SELECT 1 FROM captures WHERE node=? AND result IS NULL LIMIT 1", (node,)).fetchone():
                raise CaptureConflict("CAPTURE_OUTCOME_PENDING", "A node capture still needs a verified outcome")
            token = uuid4().hex
            db.execute(
                "INSERT INTO captures (node, actor, request_id, observed_revision, token) VALUES (?, ?, ?, ?, ?)",
                (node, actor, request_id, expected, token),
            )
            if policy is not None:
                db.execute("INSERT INTO capture_policies VALUES (?, ?)", (token, policy))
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
        policy = recorder.policy if isinstance(recorder, _PiStillRecorder) else None
        token, previous, created = self._admit(node, actor, request_id, expected, current, policy)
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
                except PiStillProfileMismatch as error:
                    return self._remember(token, {"state": error.stage}), created
                except PiStillOpticsMismatch:
                    return self._remember(token, {"state": "optics_readback_failed"}), created
            return self._finish(token, workspace / "observation", node, request_id), created
        except FileNotFoundError:
            if created:
                logger.exception("An admitted capture did not produce a complete observation")
        except Exception:
            logger.exception("An admitted capture has no verified outcome")
        raise CaptureConflict("CAPTURE_OUTCOME_UNCERTAIN", "The admitted capture needs outcome verification")

    def capture_status(self, node, actor, request_id, expected):
        """Observe one admitted request without replaying it or reconciling an outcome."""
        with self._read_db() as db:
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

    def select_archive(self, node, revision, *, expected, provenance=None):
        """Pin a completed capture for existing readers, or restore the startup archive."""
        if any(value is not None and (not isinstance(value, str) or not SHA256_HEX.fullmatch(value))
               for value in (revision, expected)):
            raise ValueError("Select exact observation revisions")
        if revision is not None and provenance not in ("physical", "simulated"):
            raise ValueError("Select physical or simulated provenance for the candidate")
        with self._node_guard(node) as acquired:
            if not acquired:
                raise CaptureConflict("CAPTURE_WORKER_ACTIVE", "A journal operation is still active")
            with closing(sqlite3.connect(self.directory / "requests.sqlite")) as db, db:
                selected = self._selected(db, node)
                current = selected[1] if selected is not None else None
                if current != expected and current != revision:
                    raise CaptureConflict("OBSERVATION_CHANGED", "The local archive selection changed")
                if revision is None:
                    db.execute("DELETE FROM selected_observations WHERE node=?", (node,))
                    return {"node_id": node, "state": "startup_archive"}

                candidate = db.execute("""
                    SELECT token, result FROM captures
                    WHERE node=? AND json_extract(result, '$.state')='completed'
                      AND json_extract(result, '$.observation_revision')=?
                    ORDER BY rowid DESC LIMIT 1
                """, (node, revision)).fetchone()
                if candidate is None:
                    raise CaptureConflict("CAPTURE_NOT_FOUND", "No completed capture has the selected revision")
                token, result = candidate
                _, observation, _ = load_archive(self._bundle(token), node, revision)
                receipt = json.loads(result)
                if observation["capture_id"] != receipt.get("capture_id") or observation["provenance"]["kind"] != provenance:
                    raise ValueError("The capture identity or provenance does not match the selected archive")
                db.execute("""
                    INSERT INTO selected_observations (node, token, revision) VALUES (?, ?, ?)
                    ON CONFLICT(node) DO UPDATE SET token=excluded.token, revision=excluded.revision
                """, (node, token, revision))
                return {"node_id": node, "state": "selected", "observation_revision": revision, "capture_id": observation["capture_id"]}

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
                    "SELECT request_id, result, policy FROM captures LEFT JOIN capture_policies USING (token) "
                    "WHERE node=? AND token=?",
                    (node, token),
                ).fetchone()
            if row is None:
                raise CaptureConflict("CAPTURE_NOT_FOUND", "No capture matches the selected node and token")
            request_id, outcome, policy = row
            if outcome is not None:
                return json.loads(outcome)
            try:
                bundle = self._bundle(token)
                if policy is not None and not bundle.exists() and not bundle.is_symlink():
                    _publish_saved_still(bundle, node, policy)
                return self._finish(token, bundle, node, request_id)
            except (OSError, ValueError, KeyError, TypeError, OverflowError, Image.DecompressionBombError) as error:
                if close_note is None:
                    raise CaptureConflict("CAPTURE_OUTCOME_UNCERTAIN", str(error)) from error
                return self._remember(token, {
                    "schema": "wanda.capture-review/v1", "node_id": node, "request_id": request_id,
                    "state": "closed_unverified", "review_note": close_note.strip(),
                    "reviewed_at_utc": datetime.now(timezone.utc).isoformat(),
                })


def _publish_saved_still(bundle, node_id, raw_policy):
    policy = load_object(raw_policy, "Pi capture policy")
    if policy.get("schema") != "wanda.pi-capture-policy/v1":
        raise ValueError("Unsupported Pi capture policy")
    profile = policy["still_profile"]
    image = bundle.parent / "capture.jpg"
    sidecar = image.with_name(f"{STILL_PRIVATE_PREFIX}{image.name}.json")
    for path in (image, sidecar):
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValueError("Use the original files at their retained capture paths")
        sync_path(path)
    sync_path(bundle.parent)
    sync_path(bundle.parent.parent)
    publish_pi_observation(
        image, bundle, node_id=node_id, source=policy["source"],
        still_profile=None if profile is None else PiStillProfile(**profile), expected_optics=policy["expected_optics"],
        focus_dioptres=policy.get("focus_dioptres"),
    )


class _PiStillRecorder:
    def __init__(self, camera, source, still_profile, expected_optics, focus_dioptres):
        self.camera = camera
        self.still_profile = still_profile
        self.focus_dioptres = focus_dioptres
        policy = {
            "schema": "wanda.pi-capture-policy/v1", "source": source,
            "still_profile": None if still_profile is None else asdict(still_profile), "expected_optics": expected_optics,
        }
        if focus_dioptres is not None:
            policy["focus_dioptres"] = focus_dioptres
        self.policy = manifest_bytes(policy)

    def __call__(self, workspace, node_id):
        image = workspace / "capture.jpg"
        options = {} if self.still_profile is None else {"still_profile": self.still_profile}
        if self.focus_dioptres is not None:
            options["focus_dioptres"] = self.focus_dioptres
        if not self.camera.capture_file_once(str(image), **options):
            raise OSError("The node did not record a still")
        _publish_saved_still(workspace / "observation", node_id, self.policy)


def pi_still_recorder(camera, source, *, still_profile=None, expected_optics=None, focus_dioptres=None):
    """Adapt the owning Pi camera instance to the protected command service."""
    return _PiStillRecorder(camera, source, still_profile, expected_optics, focus_dioptres)


def register_capture_command(app, node_id, revision, journal, recorder):
    @app.get(CAPTURE_AVAILABILITY_PATH)
    def capture_availability():
        return success_response({"schema": "wanda.capture-availability/v1", "node_id": node_id})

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
        refusal = CAPTURE_REFUSALS.get(receipt["state"])
        if refusal is not None:
            code, message = refusal
            return error_response(code=code, message=message, http_status=409)
        return success_response(receipt, http_status=201 if created else 200)
