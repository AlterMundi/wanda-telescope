from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from http.client import HTTPConnection
import json
from pathlib import Path
import subprocess
import sys
from threading import Event
from time import monotonic, sleep
from urllib.parse import urlencode

import numpy as np
import pytest
from werkzeug.serving import make_server

from camera.pi_still import PiStillBusy, save_still_evidence
from utils.observation import OBSERVATORY_PREFIX
from web.observation_access import ObservationAccess
from web.observation_archive import REVISION_HEADER, create_archive_app
from web.observation_capture import CAPTURE_PATH, CaptureConflict, CaptureJournal, pi_still_recorder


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


def receipt_url(request_id="take-one", revision=REVISION):
    return CAPTURE_PATH + "?" + urlencode({"request_id": request_id, "observed_revision": revision})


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
            "2025-12-03T00:01:02Z", {"fixture_shot": self.requests},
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


@pytest.mark.parametrize("change", (None, "jpeg", "controls", "requested_focus", "measured_focus"))
def test_local_review_recovers_a_saved_pi_still_after_process_exit(tmp_path, change):
    source = """
import os
from pathlib import Path
import sys

import numpy as np

from camera.pi_still import PiStillProfile, save_still_evidence
from dev_tools import export_pi_observation as exporting
from tests.test_observation_capture import protected_app, trigger
from web.observation_capture import pi_still_recorder

class Camera:
    def capture_file_once(self, filename, *, still_profile, focus_dioptres):
        save_still_evidence(filename, np.zeros((8, 10, 3), dtype=np.uint8),
                            {"ExposureTime": 82000, "AnalogueGain": 1.25, "LensPosition": focus_dioptres},
                            "2025-12-03T00:01:02Z", still_profile.requested_controls(),
                            requested_focus_dioptres=focus_dioptres)
        return True

export = exporting.export_pi_observation
def exit_before_publish(*args, **kwargs):
    export(*args, **kwargs)
    os._exit(77)

exporting.export_pi_observation = exit_before_publish
profile = PiStillProfile(82000, 1.25, 0, 0)
record = pi_still_recorder(Camera(), {"kind": "simulated", "fixture_id": "admitted-fixture"},
                           still_profile=profile, focus_dioptres=0.0)
trigger(protected_app(Path(sys.argv[1]), record).test_client())
"""
    store = tmp_path / "private"
    worker = subprocess.run([sys.executable, "-c", source, str(store)], capture_output=True, timeout=15)
    assert worker.returncode == 77, worker.stderr.decode()
    journal = CaptureJournal(store)
    pending, = journal.pending(NODE)
    workspace = store / pending["token"]
    jpeg = workspace / "capture.jpg"
    sidecar = workspace / ".wanda-frame-capture.jpg.json"
    image_digest = sha256(jpeg.read_bytes()).hexdigest()
    capture_id = "pi-" + sha256(sidecar.read_bytes()).hexdigest()
    bundle = workspace / "observation"
    assert not bundle.exists()
    unpublished, = workspace.glob(".wanda-observation-*/observation/latest.json")
    unpublished_manifest = unpublished.read_bytes()

    restarted_camera = SimulatedCamera()
    client = protected_app(store, recorder(restarted_camera)).test_client()
    assert client.get(receipt_url(), headers=OPERATOR).get_json()["data"]["state"] == "outcome_uncertain"
    assert trigger(client).get_json()["code"] == "CAPTURE_OUTCOME_UNCERTAIN"
    assert not bundle.exists()

    if change == "jpeg":
        jpeg.write_bytes(jpeg.read_bytes() + b"different")
    elif change is not None:
        altered = json.loads(sidecar.read_bytes())
        if change == "controls":
            altered["requested"]["exposure_us"] += 100
        elif change == "requested_focus":
            altered["requested_lens_position_dioptres"] = False
        else:
            altered["lens_position_dioptres"] = 0.5
        sidecar.write_text(json.dumps(altered))
    command = [sys.executable, "-m", "dev_tools.review_capture", str(store), "--node-id", NODE, "review", pending["token"]]
    reviewed = subprocess.run(command, text=True, capture_output=True, timeout=15)
    if change is not None:
        assert reviewed.returncode == 1 and "CAPTURE_OUTCOME_UNCERTAIN" in reviewed.stderr
        reason = {"jpeg": "do not match the Pi frame evidence", "controls": "did not verify the selected capture controls"}
        reason = reason.get(change, "did not verify the protected focus position")
        assert reason in reviewed.stderr and not bundle.exists()
        assert journal.pending(NODE) == [pending]
        assert restarted_camera.requests == 0
        return

    assert reviewed.returncode == 0, reviewed.stderr
    receipt = json.loads(reviewed.stdout)
    manifest = (bundle / "latest.json").read_bytes()
    observation = json.loads(manifest)
    assert manifest == unpublished_manifest
    assert receipt["capture_id"] == capture_id
    assert receipt["observation_revision"] == sha256(manifest).hexdigest()
    assert observation["provenance"]["fixture_id"] == "admitted-fixture"
    assert (observation["exposure_us"], observation["analogue_gain"]) == (82000, 1.25)
    assert observation["lens_position_dioptres"] == 0.0
    assert sha256((bundle / observation["image"]["path"]).read_bytes()).hexdigest() == image_digest
    assert journal.pending(NODE) == [] and journal.selected_archive(NODE) is None
    replay = trigger(client)
    assert replay.status_code == 200 and replay.get_json()["data"] == receipt
    assert restarted_camera.requests == 0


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
            journal = CaptureJournal(store)
            pending, = journal.pending(NODE)
            with pytest.raises(CaptureConflict) as active:
                journal.review_local(NODE, pending["token"], close_note="test close")
            assert active.value.code == "CAPTURE_WORKER_ACTIVE"
            with pytest.raises(CaptureConflict) as busy_selection:
                journal.select_archive(NODE, None, expected=None)
            assert busy_selection.value.code == "CAPTURE_WORKER_ACTIVE"
        finally:
            release.set()
        assert future.result(timeout=3).get_json()["code"] == "CAPTURE_OUTCOME_UNCERTAIN"

    reopened = protected_app(store, incomplete)
    assert trigger(reopened.test_client()).get_json()["code"] == "CAPTURE_OUTCOME_UNCERTAIN"
    assert trigger(reopened.test_client(), request_id="different").get_json()["code"] == "CAPTURE_OUTCOME_PENDING"
    assert len(calls) == 1

    with pytest.raises(CaptureConflict) as missing:
        journal.review_local(NODE, pending["token"])
    assert missing.value.code == "CAPTURE_OUTCOME_UNCERTAIN"
    note = "Local simulated failure reviewed; saved frame unavailable"
    closure = journal.review_local(NODE, pending["token"], close_note=note)
    assert closure["state"] == "closed_unverified"
    assert closure["review_note"] == note
    assert journal.pending(NODE) == []
    assert calls[0][0].is_dir()

    camera = SimulatedCamera()
    repaired = protected_app(store, recorder(camera)).test_client()
    response = trigger(repaired)
    assert response.status_code == 409
    assert response.get_json()["code"] == "CAPTURE_CLOSED_UNVERIFIED"
    assert note not in response.get_data(as_text=True)
    readback = repaired.get(receipt_url(), headers=OPERATOR)
    assert readback.get_json()["data"]["state"] == "closed_unverified"
    assert note not in readback.get_data(as_text=True)
    assert camera.requests == 0
    assert trigger(repaired, request_id="different").status_code == 201
    assert camera.requests == 1


def test_local_review_prefers_a_verified_archive_to_an_unverified_close(tmp_path):
    camera = SimulatedCamera()
    store = tmp_path / "private"

    def interrupted(workspace, node):
        recorder(camera)(workspace, node)
        raise OSError("Interrupted before receipt")

    assert trigger(protected_app(store, interrupted).test_client()).status_code == 409
    journal = CaptureJournal(store)
    pending, = journal.pending(NODE)
    recovered = journal.review_local(NODE, pending["token"], close_note="Fallback if genuinely unavailable")
    assert recovered["state"] == "completed"
    assert "review_note" not in recovered
    assert journal.pending(NODE) == []
    assert trigger(protected_app(store, recorder(camera)).test_client()).get_json()["data"] == recovered
    assert camera.requests == 1


def test_known_busy_refusal_can_be_replayed_and_does_not_fence_other_commands(tmp_path):
    camera = SimulatedCamera()
    camera.busy = True
    app = protected_app(tmp_path / "private", recorder(camera))
    assert trigger(app.test_client()).get_json()["code"] == "CAPTURE_CAMERA_BUSY"
    readback = app.test_client().get(receipt_url(), headers=OPERATOR).get_json()["data"]
    assert readback["state"] == "camera_busy" and "receipt" not in readback
    camera.busy = False
    assert trigger(app.test_client()).get_json()["code"] == "CAPTURE_CAMERA_BUSY"
    assert camera.requests == 1
    assert trigger(app.test_client(), request_id="new-request").status_code == 201
    assert camera.requests == 2


def test_capture_status_after_a_real_loopback_client_disconnect(tmp_path):
    entered, release = Event(), Event()
    camera = SimulatedCamera()
    record = recorder(camera)

    def delayed_still(workspace, node):
        entered.set()
        assert release.wait(timeout=5)
        record(workspace, node)

    store = tmp_path / "private"
    server = make_server("127.0.0.1", 0, protected_app(store, delayed_still), threaded=True)
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(server.serve_forever)
        try:
            def get_status():
                connection = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                try:
                    connection.request("GET", receipt_url(), headers=OPERATOR)
                    response = connection.getresponse()
                    assert response.status == 200
                    assert response.getheader("Cache-Control") == "private, no-store"
                    return json.loads(response.read())["data"]
                finally:
                    connection.close()

            command = {"node_id": NODE, "request_id": "take-one", "observed_revision": REVISION}
            caller = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            try:
                caller.request("POST", CAPTURE_PATH, body=json.dumps(command), headers={
                    **OPERATOR, "Content-Type": "application/json",
                })
                assert entered.wait(timeout=3)
            finally:
                caller.close()

            assert get_status() == {"schema": "wanda.capture-status/v1", **command, "state": "in_progress"}
            assert camera.requests == 0
            release.set()
            deadline = monotonic() + 3
            status = get_status()
            while status["state"] == "in_progress" and monotonic() < deadline:
                sleep(0.01)
                status = get_status()
            assert status["state"] == "completed"
            retained, = store.glob("*/observation/latest.json")
            assert status["receipt"]["observation_revision"] == sha256(retained.read_bytes()).hexdigest()
            assert camera.requests == 1
        finally:
            release.set()
            server.shutdown()
            running.result(timeout=3)
            server.server_close()


def test_capture_status_is_private_and_observes_but_does_not_recover_an_uncertain_request(tmp_path):
    store = tmp_path / "private"
    camera = SimulatedCamera()

    def auth(request, node, operation):
        actor = request.headers.get("X-Test-Actor")
        scopes = {"operator": "capture", "another-operator": "capture", "reader": "read"}
        return ObservationAccess(actor, node == NODE and scopes.get(actor) == operation)

    def interrupted(workspace, node):
        recorder(camera)(workspace, node)
        raise OSError("Simulated interruption after publishing files")

    client = protected_app(store, interrupted, auth).test_client()
    assert trigger(client).get_json()["code"] == "CAPTURE_OUTCOME_UNCERTAIN"
    assert client.get(receipt_url()).status_code == 401
    assert client.get(receipt_url(), headers={"X-Test-Actor": "reader"}).status_code == 403
    foreign = client.get(receipt_url(), headers={"X-Test-Actor": "another-operator"})
    wonky = client.get(receipt_url(revision="0" * 64), headers=OPERATOR)
    assert foreign.status_code == 404 and foreign.get_json()["code"] == "CAPTURE_NOT_FOUND"
    assert wonky.status_code == 409 and wonky.get_json()["code"] == "CAPTURE_REQUEST_CONFLICT"
    assert client.get(receipt_url() + "&request_id=again", headers=OPERATOR).status_code == 400
    for _ in range(2):
        status = client.get(receipt_url(), headers=OPERATOR).get_json()["data"]
        assert status["state"] == "outcome_uncertain" and "receipt" not in status

    journal = CaptureJournal(store)
    pending, = journal.pending(NODE)
    recovered = journal.review_local(NODE, pending["token"])
    reopened = protected_app(store, recorder(camera), auth).test_client()
    assert reopened.get(receipt_url(), headers=OPERATOR).get_json()["data"]["receipt"] == recovered
    assert camera.requests == 1


def test_owner_selects_a_verified_capture_for_running_readers_and_current_admission(tmp_path):
    store = tmp_path / "private"
    camera = SimulatedCamera()

    def auth(request, node, operation):
        actor = request.headers.get("X-Test-Actor")
        allowed = {"reader-one": {"read"}, "reader-two": {"read"}, "operator": {"capture"}}
        return ObservationAccess(actor, node == NODE and operation in allowed.get(actor, set()))

    one = protected_app(store, recorder(camera), auth).test_client()
    two = protected_app(store, recorder(camera), auth).test_client()

    def read(client, name, actor, revision=None):
        headers = {"X-Test-Actor": actor}
        if revision is not None:
            headers[REVISION_HEADER] = revision
        return client.get(OBSERVATORY_PREFIX + name, headers=headers)

    receipt = trigger(one).get_json()["data"]
    revision = receipt["observation_revision"]
    _, = store.glob("*/observation/latest.json")
    assert read(one, "/latest.json", "reader-one").data == MANIFEST
    assert read(two, "/status", "reader-two").get_json()["data"]["observation_revision"] == REVISION

    selector = [sys.executable, "-m", "dev_tools.review_capture", str(store), "--node-id", NODE]
    selected = subprocess.run(
        [*selector, "select", revision, "--expected", "startup", "--provenance", "simulated"],
        check=True, text=True, capture_output=True,
    )
    assert json.loads(selected.stdout)["capture_id"] == receipt["capture_id"]

    old_media = "/" + json.loads(MANIFEST)["image"]["path"]
    for client, actor in ((one, "reader-one"), (two, "reader-two")):
        status = read(client, "/status", actor).get_json()["data"]
        stale = read(client, "/latest.json", actor, REVISION)
        assert stale.status_code == 409 and stale.get_json()["code"] == "OBSERVATION_CHANGED"
        manifest = read(client, "/latest.json", actor, revision)
        observation = manifest.get_json()
        media_path = "/" + observation["image"]["path"]
        assert status["observation_revision"] == sha256(manifest.data).hexdigest() == revision
        assert status["latest_capture_id"] == receipt["capture_id"] == observation["capture_id"]
        image = read(client, media_path, actor, revision)
        assert image.headers[REVISION_HEADER] == revision
        assert sha256(image.data).hexdigest() == observation["image"]["sha256"]
        assert read(client, media_path, "stranger").status_code == 403
        assert read(client, old_media, actor).status_code == 404
        assert read(client, old_media, actor, REVISION).status_code == 409

    assert trigger(two).get_json()["data"] == receipt  # The old exact request can still be read or replayed.
    assert trigger(two, request_id="stale-base").get_json()["code"] == "OBSERVATION_CHANGED"
    next_capture = trigger(two, request_id="second", revision=revision).get_json()["data"]
    next_revision = next_capture["observation_revision"]
    assert next_revision != revision and camera.requests == 2

    journal = CaptureJournal(store)
    with pytest.raises(CaptureConflict, match="selection changed"):
        journal.select_archive(NODE, next_revision, expected=None, provenance="simulated")
    with pytest.raises(ValueError, match="provenance"):
        journal.select_archive(NODE, next_revision, expected=revision, provenance="physical")
    next_manifest = next(path for path in store.glob("*/observation/latest.json") if sha256(path.read_bytes()).hexdigest() == next_revision)
    next_manifest.write_bytes(b"incomplete manifest")
    with pytest.raises(ValueError, match="selected revision"):
        journal.select_archive(NODE, next_revision, expected=revision, provenance="simulated")
    assert read(two, "/status", "reader-two").get_json()["data"]["observation_revision"] == revision

    restored = subprocess.run(
        [*selector, "select", "startup", "--expected", revision], check=True, text=True, capture_output=True,
    )
    assert json.loads(restored.stdout)["state"] == "startup_archive"
    assert read(two, "/latest.json", "reader-two").data == MANIFEST
