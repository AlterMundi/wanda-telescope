from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
from threading import Event

import numpy as np

from camera.pi_still import PiStillBusy, save_still_evidence
from web.observation_access import ObservationAccess
from web.observation_archive import create_archive_app
from web.observation_capture import CAPTURE_PATH, CaptureJournal, pi_still_recorder


BUNDLE = Path(__file__).resolve().parents[1] / "fixtures/observations/fixed-night-v1"
MANIFEST = (BUNDLE / "latest.json").read_bytes()
NODE = json.loads(MANIFEST)["node_id"]
REVISION = sha256(MANIFEST).hexdigest()
OPERATOR = {"X-Test-Actor": "operator"}


def authorization(request, node, operation):
    actor = request.headers.get("X-Test-Actor")
    return ObservationAccess(actor, node == NODE and actor == "operator" and operation == "capture")


def protected_app(directory, record, authorize=authorization):
    return create_archive_app(
        BUNDLE, node_id=NODE, revision=REVISION, authorize=authorize, journal=CaptureJournal(directory), recorder=record,
    )


def trigger(client, request_id="take-one", headers=OPERATOR, revision=REVISION):
    command = {"node_id": NODE, "request_id": request_id, "observed_revision": revision}
    return client.post(CAPTURE_PATH, json=command, headers=headers)


class SimulatedCamera:
    def __init__(self):
        self.requests = 0
        self.busy = False

    def capture_file_once(self, filename):
        self.requests += 1
        if self.busy:
            raise PiStillBusy("Test camera busy")
        save_still_evidence(
            filename, np.zeros((8, 10, 3), dtype=np.uint8),
            {"ExposureTime": 82_000, "AnalogueGain": 1.25},
            "2025-12-03T00:01:02Z", {},
        )
        return True


def recorder(camera):
    return pi_still_recorder(camera, {"kind": "simulated", "fixture_id": "capture-command-test"})


def test_capture_receipt_survives_reopen_and_scope_is_checked_before_replay(tmp_path):
    camera = SimulatedCamera()
    store = tmp_path / "private"
    client = protected_app(store, recorder(camera)).test_client()
    assert trigger(client, headers={}).status_code == 401
    assert trigger(client, headers={"X-Test-Actor": "reader"}).status_code == 403
    assert trigger(client, revision="0" * 64).get_json()["code"] == "OBSERVATION_CHANGED"
    assert camera.requests == 0

    response = trigger(client)
    assert response.status_code == 201
    receipt = response.get_json()["data"]
    assert receipt["state"] == "completed"
    paths = list(store.glob("*/observation/latest.json"))
    assert len(paths) == 1
    manifest = paths[0].read_bytes()
    result = json.loads(manifest)
    assert receipt["capture_id"] == result["capture_id"]
    assert receipt["observation_revision"] == sha256(manifest).hexdigest()
    assert result["provenance"]["kind"] == "simulated"
    assert result["exposure_us"] == 82_000 and result["analogue_gain"] == 1.25

    reopened = protected_app(store, recorder(camera)).test_client()
    assert trigger(reopened).status_code == 200
    assert trigger(reopened).get_json()["data"] == receipt
    assert trigger(reopened, revision="0" * 64).get_json()["code"] == "CAPTURE_REQUEST_CONFLICT"
    revoked = protected_app(store, recorder(camera), lambda *_: ObservationAccess("operator")).test_client()
    assert trigger(revoked).status_code == 403
    assert camera.requests == 1


def test_recovers_complete_archive_after_interrupted_command_without_another_exposure(tmp_path):
    camera = SimulatedCamera()
    record = recorder(camera)

    def interrupted(workspace, node):
        record(workspace, node)
        raise OSError("Interrupted after publishing capture evidence")

    store = tmp_path / "private"
    missing = trigger(protected_app(store, interrupted).test_client())
    assert missing.status_code == 409 and missing.get_json()["code"] == "CAPTURE_OUTCOME_UNCERTAIN"
    recovered = trigger(protected_app(store, record).test_client())
    assert recovered.status_code == 200 and recovered.get_json()["data"]["state"] == "completed"
    assert camera.requests == 1


def test_concurrent_and_unverified_requests_do_not_issue_another_capture(tmp_path):
    entered, release = Event(), Event()
    calls = []

    def incomplete(workspace, node):
        calls.append((workspace, node))
        entered.set()
        assert release.wait(timeout=3)
        raise OSError("Capture outcome unavailable")

    store = tmp_path / "private"
    app = protected_app(store, incomplete)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(lambda: trigger(app.test_client()))
        try:
            assert entered.wait(timeout=2)
            assert trigger(app.test_client()).get_json()["code"] == "CAPTURE_OUTCOME_UNCERTAIN"
            assert trigger(app.test_client(), request_id="different").get_json()["code"] == "CAPTURE_OUTCOME_PENDING"
        finally:
            release.set()
        assert future.result(timeout=3).get_json()["code"] == "CAPTURE_OUTCOME_UNCERTAIN"

    reopened = protected_app(store, incomplete)
    assert trigger(reopened.test_client()).get_json()["code"] == "CAPTURE_OUTCOME_UNCERTAIN"
    assert trigger(reopened.test_client(), request_id="different").get_json()["code"] == "CAPTURE_OUTCOME_PENDING"
    assert len(calls) == 1


def test_known_busy_refusal_can_be_replayed_and_does_not_fence_other_commands(tmp_path):
    camera = SimulatedCamera()
    camera.busy = True
    app = protected_app(tmp_path / "private", recorder(camera))
    assert trigger(app.test_client()).get_json()["code"] == "CAPTURE_CAMERA_BUSY"
    camera.busy = False
    assert trigger(app.test_client()).get_json()["code"] == "CAPTURE_CAMERA_BUSY"
    assert camera.requests == 1
    assert trigger(app.test_client(), request_id="new-request").status_code == 201
    assert camera.requests == 2
