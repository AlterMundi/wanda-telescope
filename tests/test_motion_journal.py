from contextlib import closing
from http.client import HTTPConnection
import json
import sqlite3
import subprocess
import sys
from threading import Thread

import pytest
from werkzeug.serving import make_server

import config
from dev_tools.wanda_motion import MotionConflict, SimulatedMountControl
from dev_tools.wanda_observation import MOUNT_COMMANDS, MOUNT_STATUS, NODE_ID, create_fixture
from mount.equatorial_bench import MotionRefused
from web.observation_access import ObservationAccess


ENVELOPE = {"ra_range_deg": [-90, 90], "dec_range_deg": [-60, 60]}
ACTOR = "human:mount-reader"


def mounted(directory):
    return SimulatedMountControl(ENVELOPE, slew_deg_s=4, ra_tracking_sign=1, clock=lambda: 0, journal_directory=directory)


def command(motion, operation_id, operation, **fields):
    status = motion.status()
    return {
        "node_id": NODE_ID, "operation_id": operation_id, "operation": operation,
        "calibration_revision": status["calibration_revision"], "control_revision": status["control_revision"],
        **fields,
    }


def test_journal_exclusive_ownership_and_replay_across_controller_restart(tmp_path):
    journal = tmp_path / "journal"
    first = mounted(journal)
    try:
        first.confirm_local_home()
        stop = command(first, "saved-stop", "stop")
        receipt, created = first.command(ACTOR, stop)
        assert created
        with pytest.raises(ValueError, match="active controller"):
            mounted(journal)
    finally:
        first.close()

    restarted = mounted(journal)
    try:
        assert restarted.status()["state"] == "unhomed"
        assert restarted.command(ACTOR, stop) == (receipt, False)
        with pytest.raises(MotionConflict) as conflict:
            restarted.command(ACTOR, {**stop, "operation": "track"})
        assert conflict.value.code == "MOTION_ID_CONFLICT"
        assert restarted.command_status(NODE_ID, "human:other", stop["operation_id"]) is None
        restarted.confirm_local_home()
        restarted.command(ACTOR, command(restarted, "fresh-track", "track"))
        assert restarted.command(ACTOR, stop) == (receipt, False)
        assert restarted.status()["state"] == "tracking"
    finally:
        restarted.close()


CRASH_AFTER_EFFECT = """
import json
import os
from pathlib import Path
import sys

from tests.test_motion_journal import ACTOR, mounted, command

journal, evidence = map(Path, sys.argv[1:])
controller = mounted(journal)
controller.confirm_local_home()
request = command(controller, "interrupted-slew", "slew", target={"ra_deg": 25, "dec_deg": -9})

def crash_after_effect(key, receipt):
    retained = controller._journal.lookup(key)
    assert retained[1] == "pending"
    assert receipt["state"] == controller.status()["state"] == "slewing"
    with evidence.open("x") as stream:
        json.dump({"command": request, "applied_state": receipt["state"]}, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os._exit(73)

controller._journal.remember_acceptance = crash_after_effect
controller.command(ACTOR, request)
"""


def test_real_process_loss_keeps_uncertain_effect_and_requires_local_recovery(tmp_path):
    journal, witness = tmp_path / "journal", tmp_path / "effect.json"
    result = subprocess.run([sys.executable, "-c", CRASH_AFTER_EFFECT, str(journal), str(witness)],
                            text=True, capture_output=True, timeout=10)
    assert result.returncode == 73, result.stderr
    effect = json.loads(witness.read_bytes())
    assert effect["applied_state"] == "slewing"
    request = effect["command"]
    motion = mounted(journal)
    try:
        status = motion.status()
        assert status["state"] == "fault" and not status["reference_valid"]
        assert status["fault"] == "MOTION_OUTCOME_UNCERTAIN"
        state = motion.command_status(NODE_ID, ACTOR, request["operation_id"])
        assert state["state"] == "outcome_uncertain" and state["receipt"] is None
        with pytest.raises(MotionConflict) as conflict:
            motion.command(ACTOR, request)
        assert conflict.value.code == "MOTION_OUTCOME_UNCERTAIN"
        with pytest.raises(MotionConflict) as conflict:
            motion.command(ACTOR, command(motion, "new-track", "track"))
        assert conflict.value.code == "MOTION_RECOVERY_REQUIRED"
        stop, created = motion.command(ACTOR, command(motion, "fresh-stop", "stop"))
        assert created and stop["state"] == "fault"
        with pytest.raises(MotionRefused):
            motion.confirm_local_home()
        with pytest.raises(MotionRefused):
            motion.acknowledge_local_recovery(power_available=True, limits_clear=False)
        motion.acknowledge_local_recovery(power_available=True, limits_clear=True)
        assert motion.status()["state"] == "unhomed"
        assert motion.command_status(NODE_ID, ACTOR, request["operation_id"])["state"] == "outcome_uncertain"
        motion.confirm_local_home()
        state = motion.command_status(NODE_ID, ACTOR, request["operation_id"])
        assert state["state"] == "closed_unverified" and state["receipt"] is None
        with pytest.raises(MotionConflict) as conflict:
            motion.command(ACTOR, request)
        assert conflict.value.code == "MOTION_CLOSED_UNVERIFIED"
        assert motion.command(ACTOR, command(motion, "now-track", "track"))[0]["state"] == "tracking"
    finally:
        motion.close()


def test_failed_acceptance_latches_fault_and_known_refusal_preserves_admission(tmp_path, monkeypatch):
    motion = mounted(tmp_path / "journal")
    try:
        refused = command(motion, "safe-refusal", "track")
        with pytest.raises(MotionConflict) as conflict:
            motion.command(ACTOR, refused)
        assert conflict.value.code == "MOTION_REFUSED"
        assert motion.command_status(NODE_ID, ACTOR, refused["operation_id"]) is None
        motion.confirm_local_home()

        def storage_failure(*_):
            raise sqlite3.OperationalError("test receipt failure")

        monkeypatch.setattr(motion._journal, "remember_acceptance", storage_failure)
        accepted = command(motion, refused["operation_id"], "track")
        with pytest.raises(MotionConflict) as conflict:
            motion.command(ACTOR, accepted)
        assert conflict.value.code == "MOTION_OUTCOME_UNCERTAIN"
        assert motion.command_status(NODE_ID, ACTOR, accepted["operation_id"])["state"] == "outcome_uncertain"
        assert motion.status()["fault"] == "MOTION_OUTCOME_UNCERTAIN"
    finally:
        motion.close()


def test_http_retained_motion_status_is_authorized_and_actor_scoped(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LOCAL_MODE", True)
    monkeypatch.setenv("MOCK_MOUNT", "1")
    motion = mounted(tmp_path / "journal")
    permissions = {"mount-reader": {"motion", "read"}, "other": {"motion"}, "camera": {"read", "capture"}}

    def authorize(request, node_id, operation):
        actor = request.cookies.get("__Host-home")
        return ObservationAccess("human:" + actor if actor else None, operation in permissions.get(actor, ()))

    captures = tmp_path / "captures"
    captures.mkdir()
    wanda, app = create_fixture(captures, authorize=authorize, motion=motion)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def call(path, actor="mount-reader", body=None):
        headers = {"Cookie": f"__Host-home={actor}"} if actor else {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=3)) as connection:
            connection.request("GET" if body is None else "POST", path, json.dumps(body) if body else None, headers)
            response = connection.getresponse()
            assert response.getheader("Cache-Control") == "private, no-store"
            return response.status, json.loads(response.read())

    try:
        assert call(MOUNT_STATUS, "camera")[0] == 200
        motion.confirm_local_home()
        track = command(motion, "remote-track", "track")
        response, admitted = call(MOUNT_COMMANDS, body=track)
        assert response == 201 and admitted["data"]["state"] == "tracking"
        status_path = MOUNT_COMMANDS + "?operation_id=remote-track"
        assert call(status_path, None)[0] == 401
        assert call(status_path, "camera")[0] == 403
        assert call(status_path, "other")[0] == 404
        code, retained = call(status_path)
        assert code == 200 and retained["data"]["state"] == "accepted"
        assert retained["data"]["receipt"] == admitted["data"]
        assert call(status_path + "&operation_id=duplicate")[0] == 400
        permissions["mount-reader"].remove("motion")
        assert call(status_path)[0] == call(MOUNT_COMMANDS, body=track)[0] == 403
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
        wanda.cleanup()
        motion.close()
