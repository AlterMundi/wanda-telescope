from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
from http.client import HTTPConnection
import json
from pathlib import Path
from threading import Thread
from unittest.mock import Mock

import cv2
import numpy as np
import pytest
from werkzeug.serving import make_server

import config
from dev_tools.wanda_motion import MotionConflict, SimulatedMountControl
from dev_tools.wanda_observation import MOUNT_COMMANDS, MOUNT_STATUS, PREFIX, create_fixture, export_baseline, run_baseline
from web.observation_access import ObservationAccess


BUNDLE = Path(__file__).resolve().parents[1] / "fixtures/observations/fixed-night-v1"
ENVELOPE = BUNDLE.parents[2] / "mount" / "envelope-example.json"


@pytest.fixture(autouse=True)
def simulated_node(monkeypatch):
    monkeypatch.setattr(config, "LOCAL_MODE", True)
    monkeypatch.setenv("MOCK_MOUNT", "1")


def read_bundle(root):
    status, latest, preview = (
        json.loads((root / f"{name}.json").read_text())
        for name in ("status", "latest", "preview")
    )
    references = [latest["image"], *(frame["image"] for frame in preview["frames"])]
    for image in references:
        contents = (root / image["path"]).read_bytes()
        assert hashlib.sha256(contents).hexdigest() == image["sha256"]
        assert len(contents) == image["byte_count"]
        pixels = cv2.imdecode(np.frombuffer(contents, dtype=np.uint8), cv2.IMREAD_COLOR)
        assert pixels.shape[:2] == (image["height_px"], image["width_px"])
        del image["sha256"], image["byte_count"]
    return status, latest, preview


def test_export_replays_pinned_fixed_camera_session(tmp_path):
    output = tmp_path / "generated"
    export_baseline(output)
    status, observation, preview = read_bundle(output)
    assert (status, observation, preview) == read_bundle(BUNDLE)
    assert status["session"] == {
        "id": "fixed-night-baseline", "state": "completed", "completed_images": 2, "total_images": 2,
    }
    assert status["latest_capture_id"] == observation["capture_id"] == "wanda-fixture-01-000002"
    assert status["node_id"] == observation["node_id"] == preview["node_id"]
    assert observation["provenance"]["kind"] == preview["provenance"] == "simulated"
    assert observation["orientation"]["sky_solution"] is None
    assert observation["exposure_us"] == 100_000
    assert observation["analogue_gain"] == 2.0
    assert [frame["offset_ms"] for frame in preview["frames"]] == [0, 250, 500]
    assert preview["duration_ms"] == 750
    assert len({(output / frame["image"]["path"]).read_bytes() for frame in preview["frames"]}) == 3


def test_capture_replay_does_not_replace_latest_or_create_another_image(tmp_path):
    wanda, app = create_fixture(tmp_path)
    try:
        client = app.test_client()
        assert client.get(PREFIX + "/latest").status_code == 404
        assert client.get(MOUNT_STATUS).status_code == 404
        assert client.get(PREFIX + "/media/unknown.jpg").status_code == 404
        assert client.post("/api/session/start", json={}).status_code == 404
        assert client.post(PREFIX + "/capture", json={"request_id": ".."}).status_code == 400
        route = PREFIX + "/capture"
        first = client.post(route, json={"request_id": "holodeck-01"})
        second = client.post(route, json={"request_id": "holodeck-02"})
        replay = client.post(route, json={"request_id": "holodeck-01"})
        assert first.status_code == second.status_code == 201
        assert replay.status_code == 200
        assert replay.get_json() == first.get_json()
        assert second.get_json() == client.get(PREFIX + "/latest").get_json()
        assert second.get_json()["data"]["capture_id"] == "wanda-fixture-01-000002"
        assert len(list(tmp_path.glob("capture_*.jpg"))) == 2
        image = first.get_json()["data"]["image"]
        with client.get(PREFIX + "/" + image["path"]) as jpeg:
            assert jpeg.content_type == image["mime_type"]
            assert hashlib.sha256(jpeg.get_data()).hexdigest() == image["sha256"]
    finally:
        wanda.cleanup()


def test_remote_simulated_motion_requires_grant_and_preserves_the_local_interlock(tmp_path):
    now = Mock(return_value=0.0)
    envelope = json.loads(ENVELOPE.read_text())
    motion = SimulatedMountControl(envelope, slew_deg_s=4, ra_tracking_sign=1, clock=now)
    with pytest.raises(ValueError, match="server-side authorization"):
        create_fixture(tmp_path, motion=motion)
    permissions = {"camera": {"read", "capture"}, "mount": {"read", "motion"}}

    def authorize(request, node_id, operation):
        identity = request.cookies.get("__Host-home")
        scopes = permissions.get(identity)
        return ObservationAccess(
            f"user:{identity}" if scopes is not None else None,
            scopes is not None and operation in scopes and node_id == "wanda-fixture-01",
        )

    wanda, app = create_fixture(tmp_path, authorize=authorize, motion=motion)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()

    def call(path, actor="mount", payload=None):
        headers = {"Cookie": f"__Host-home={actor}"} if actor else {}
        method = "GET" if payload is None else "POST"
        if payload is not None:
            headers["Content-Type"] = "application/json"
        with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=2)) as connection:
            connection.request(method, path, None if payload is None else json.dumps(payload), headers)
            response = connection.getresponse()
            assert response.getheader("Cache-Control") == "private, no-store"
            return response.status, json.loads(response.read())

    def command(state, operation, operation_id, **args):
        return {
            "node_id": state["node_id"], "operation": operation, "operation_id": operation_id,
            "calibration_revision": state["calibration_revision"], "control_revision": state["control_revision"],
            **args,
        }

    try:
        assert call(MOUNT_STATUS, None)[0] == 401
        status, unhomed = call(MOUNT_STATUS, "camera")
        assert status == 200 and unhomed["data"]["state"] == "unhomed"
        target = {"ra_deg": 12, "dec_deg": -6}
        slew = command(unhomed["data"], "slew", "test-slew", target=target)
        assert call(MOUNT_COMMANDS, "camera", slew)[0] == 403
        assert call(PREFIX + "/capture", "mount", {"request_id": "forbidden"})[0] == 403
        assert call(MOUNT_COMMANDS, "mount", slew)[1]["code"] == "MOTION_REFUSED"
        assert call(MOUNT_COMMANDS, "mount", {**slew, "operation": "home"})[0] == 400

        motion.confirm_local_home()
        assert call(MOUNT_COMMANDS, "mount", slew)[1]["code"] == "MOTION_STATE_CHANGED"
        ready = call(MOUNT_STATUS)[1]["data"]
        slew = command(ready, "slew", "test-slew", target=target)
        assert call(MOUNT_COMMANDS, "mount", {**slew, "calibration_revision": "0" * 64})[1]["code"] == "MOTION_CALIBRATION_CHANGED"
        assert call(MOUNT_COMMANDS, "mount", {**slew, "target": {"ra_deg": 101, "dec_deg": 0}})[1]["code"] == "MOTION_REFUSED"
        with ThreadPoolExecutor(max_workers=2) as clients:
            first, duplicate = sorted(clients.map(
                lambda _: call(MOUNT_COMMANDS, "mount", slew), range(2),
            ), key=lambda reply: reply[0], reverse=True)
        accepted, receipt = first
        assert accepted == 201 and receipt["data"]["state"] == "slewing"
        assert duplicate == (200, receipt)
        assert receipt["data"]["provenance"] == "simulated"
        assert call(MOUNT_COMMANDS, "mount", slew) == (200, receipt)
        assert call(MOUNT_COMMANDS, "mount", {**slew, "target": {"ra_deg": 13, "dec_deg": -6}})[1]["code"] == "MOTION_ID_CONFLICT"
        now.return_value = 1.0
        assert call(MOUNT_STATUS)[1]["data"]["position"] == {"ra_deg": 4, "dec_deg": -2}

        stop = command(ready, "stop", "test-stop")
        stopped, stop_receipt = call(MOUNT_COMMANDS, "mount", stop)
        assert stopped == 201 and stop_receipt["data"]["state"] == "ready"
        now.return_value = 5.0
        after_stop = call(MOUNT_STATUS)[1]["data"]
        assert after_stop["position"] == {"ra_deg": 4, "dec_deg": -2}
        track = command(after_stop, "track", "test-track")
        assert call(MOUNT_COMMANDS, "mount", track)[1]["data"]["state"] == "tracking"
        assert call(MOUNT_COMMANDS, "mount", stop) == (200, stop_receipt)
        assert call(MOUNT_STATUS)[1]["data"]["state"] == "tracking"

        motion.trip_local_fault("DRIVE_POWER_LOSS")
        fault = call(MOUNT_STATUS)[1]["data"]
        assert fault["state"] == "fault" and not fault["reference_valid"]
        assert call(MOUNT_COMMANDS, "mount", command(fault, "track", "test-fault-track"))[1]["code"] == "MOTION_REFUSED"
        assert call(MOUNT_COMMANDS, "mount", command(fault, "stop", "test-fault-stop"))[1]["data"]["fault"] == "DRIVE_POWER_LOSS"
        permissions["mount"].remove("motion")
        assert call(MOUNT_COMMANDS, "mount", track)[0] == 403

        restarted = SimulatedMountControl(envelope, slew_deg_s=4, ra_tracking_sign=1, clock=now)
        with pytest.raises(MotionConflict) as error:
            restarted.command("user:mount", stop)
        assert error.value.code == "MOTION_STATE_CHANGED"
    finally:
        server.shutdown()
        worker.join(timeout=2)
        server.server_close()
        wanda.cleanup()


def test_protected_observatory_http_separates_readers_and_captures(tmp_path):
    identities = {
        "reader": ("user:fixture-reader", {"read"}),
        "operator": ("user:fixture-operator", {"read", "capture"}),
        "alternate": ("user:fixture-alternate", {"read", "capture"}),
        "foreign": ("user:fixture-foreign", set()),
    }

    def authorize(request, node_id, operation):
        session = request.cookies.get("__Host-home")
        if session == "unavailable":
            raise RuntimeError("Synthetic authority outage")
        actor, permissions = identities.get(session, (None, set()))
        return ObservationAccess(actor, node_id == "wanda-fixture-01" and operation in permissions)

    wanda, app = create_fixture(tmp_path, authorize=authorize)
    server = make_server("127.0.0.1", 0, app)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()

    def call(path, session=None, payload=None, method="GET"):
        headers = {"Cookie": f"__Host-home={session}"} if session else {}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=2)) as connection:
            connection.request(method, PREFIX + path, json.dumps(payload) if payload is not None else None, headers)
            response = connection.getresponse()
            body = response.read()
            assert response.getheader("Cache-Control") == "private, no-store"
            return response.status, body

    try:
        run_baseline(wanda)
        pinned = (BUNDLE / "latest.json").read_bytes()
        latest = json.loads(pinned)
        media_path = "/" + latest["image"]["path"]
        for path in ("/status", "/latest", "/preview", media_path):
            assert call(path)[0] == 401
            assert call(path, "foreign")[0] == 403
            assert call(path, "unavailable")[0] == 503
            assert call(path, "reader", method="HEAD") == (200, b"")
        status = json.loads(call("/status", "reader")[1])["data"]
        assert status["observation_revision"] == hashlib.sha256(pinned).hexdigest()
        assert json.loads(call("/latest", "reader")[1])["data"] == latest
        assert hashlib.sha256(call(media_path, "reader")[1]).hexdigest() == latest["image"]["sha256"]
        assert json.loads(call("/preview", "reader")[1])["data"]["provenance"] == "simulated"

        capture = {
            "node_id": status["node_id"],
            "request_id": "test-capture",
            "observed_revision": status["observation_revision"],
        }
        assert call("/capture", payload=capture, method="POST")[0] == 401
        assert call("/capture", "reader", capture, method="POST")[0] == 403
        assert call("/capture", "unavailable", capture, method="POST")[0] == 503
        assert call("/capture", "operator", {"request_id": "old-format"}, method="POST")[0] == 400
        assert json.loads(call("/status", "reader")[1])["data"] == status

        accepted, receipt = call("/capture", "operator", capture, method="POST")
        assert accepted == 201
        assert json.loads(receipt)["data"]["provenance"]["kind"] == "simulated"
        assert call("/latest", "reader") == (200, receipt)
        assert call("/capture", "operator", capture, method="POST") == (200, receipt)

        stale, error = call("/capture", "alternate", capture, method="POST")
        assert stale == 409 and json.loads(error)["code"] == "OBSERVATION_CHANGED"
        current = json.loads(call("/status", "reader")[1])["data"]["observation_revision"]
        conflict, error = call("/capture", "operator", {**capture, "observed_revision": current}, method="POST")
        assert conflict == 409 and json.loads(error)["code"] == "CAPTURE_REQUEST_CONFLICT"
        assert call("/capture", "alternate", {**capture, "observed_revision": current}, method="POST")[0] == 201

        del identities["reader"]
        assert call(media_path, "reader")[0] == 401
        del identities["operator"]
        assert call("/capture", "operator", capture, method="POST")[0] == 401
        assert len(list(tmp_path.glob("capture_*.jpg"))) == 2
    finally:
        server.shutdown()
        worker.join(timeout=2)
        server.server_close()
        wanda.cleanup()
