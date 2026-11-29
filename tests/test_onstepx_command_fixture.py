from contextlib import closing
from hashlib import sha256
from http.client import HTTPConnection
import json
import subprocess
import sys
from threading import Thread
from time import time

from flask import request as incoming
import pytest
from werkzeug.serving import make_server

import config
from dev_tools.onstepx_command_fixture import JournaledOnStepXFixture
from dev_tools.wanda_observation import MOUNT_COMMANDS, MOUNT_STATUS, NODE_ID, create_fixture
from mount.motion_journal import MotionConflict
from mount.onstepx_motion import OnStepXMotion
from tests.test_motion_journal import ACTOR, command
from tests.test_onstepx_motion import FIRMWARE, MotionPort, READY, REPLIES, SLEWING, TARGET, TRACKING
from mount.onstepx_evidence import utc_time
from utils.observation import manifest_bytes
from web import observation_home
from web.observation_access import ObservationAccess


HOME = b"nNpHET320#"


class FixturePort(MotionPort):
    def __init__(self, initial_status=HOME, *, lose_goto_reply=False):
        super().__init__({**REPLIES, b":GU#": initial_status})
        if lose_goto_reply:
            self.responses[b":MS#"] = b""

    def write(self, command):
        status = {b":MS#": SLEWING, b":Q#": TRACKING, b":Td#": READY, b":Te#": TRACKING}.get(command)
        if status is not None:
            self.responses[b":GU#"] = status
        return super().write(command)


def selected_mount(directory, port, permit):
    return JournaledOnStepXFixture(
        OnStepXMotion(port, FIRMWARE, timeout=0.25), directory,
        node_id=NODE_ID, targets={"fixed-field": TARGET}, bench_revision="1" * 64, permit=permit,
    )


def test_http_serial_fixture_requires_scope_local_permit_and_one_target(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LOCAL_MODE", True)
    monkeypatch.setenv("MOCK_MOUNT", "1")
    port = FixturePort()
    permit_calls = []
    allow = False

    def permit(request, target, side):
        permit_calls.append((request["operation"], target, side))
        return allow and target == TARGET and side == "east"

    permissions = {"mount-reader": {"read", "motion"}, "camera": {"read", "capture"}, "other": {"motion"}}

    def authorize(request, node_id, operation):
        actor = request.cookies.get("__Host-home")
        assert node_id == NODE_ID
        return ObservationAccess("human:" + actor if actor else None, operation in permissions.get(actor, ()))

    with closing(selected_mount(tmp_path / "journal", port, permit)) as mount:
        captures = tmp_path / "captures"
        captures.mkdir()
        wanda, app = create_fixture(captures, authorize=authorize, motion=mount)
        server = make_server("127.0.0.1", 0, app, threaded=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def call(path, actor="mount-reader", *, body=None):
            headers = {"Cookie": f"__Host-home={actor}"} if actor else {}
            if body is not None:
                headers["Content-Type"] = "application/json"
            with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=3)) as connection:
                connection.request("GET" if body is None else "POST", path, json.dumps(body) if body else None, headers)
                response = connection.getresponse()
                assert response.getheader("Cache-Control") == "private, no-store"
                return response.status, json.loads(response.read())

        try:
            code, status = call(MOUNT_STATUS, "camera")
            assert code == 200 and status["data"]["provenance"] == "simulated"
            assert status["data"]["targets"] == ["fixed-field"]
            request = command(mount, "http-slew", "slew", target={"id": "fixed-field"})
            assert call(MOUNT_COMMANDS, None, body=request)[0] == 401
            assert call(MOUNT_COMMANDS, "camera", body=request)[0] == 403
            assert call(MOUNT_COMMANDS, body={**request, "target": {"ra_deg": 25, "dec_deg": -9}})[0] == 400
            assert call(MOUNT_COMMANDS, body=request)[1]["code"] == "MOTION_RECOVERY_REQUIRED"
            assert b":MS#" not in port.sent

            mount.confirm_local_home(lambda readback: readback["pier_side"] == "east")
            request = command(mount, "http-slew", "slew", target={"id": "fixed-field"})
            assert call(MOUNT_COMMANDS, body={**request, "target": {"id": "unknown"}})[0] == 409
            assert call(MOUNT_COMMANDS, body=request)[1]["code"] == "MOTION_REFUSED"
            assert b":MS#" not in port.sent
            allow = True
            code, accepted = call(MOUNT_COMMANDS, body=request)
            assert code == 201
            assert permit_calls == [("slew", TARGET, "east"), ("slew", TARGET, "east")]
            assert accepted["data"]["provenance"] == "simulated"
            assert accepted["data"]["wire_ack"]["controller_status"]["goto_active"]
            assert accepted["data"]["wire_ack"]["start_pier_side"] == "east"
            assert accepted["data"]["command_sha256"] == sha256(manifest_bytes(request)).hexdigest()
            assert accepted["data"]["bench_revision"] == "1" * 64
            started, replied = map(utc_time, accepted["data"]["wire_interval_utc"])
            assert started <= replied
            wire = port.sent.copy()
            assert call(MOUNT_COMMANDS, body=request) == (200, accepted)

            retained = MOUNT_COMMANDS + "?operation_id=http-slew"
            assert call(retained, None)[0] == 401
            assert call(retained, "camera")[0] == 403
            assert call(retained, "other")[0] == 404
            assert call(retained)[1]["data"]["receipt"] == accepted["data"]
            assert wire == port.sent and wire.count(b":MS#") == 1

            stop = command(mount, "http-stop", "stop")
            code, stopped = call(MOUNT_COMMANDS, body=stop)
            assert code == 201 and stopped["data"]["wire_ack"]["controller_idle_reported"]
            assert port.sent[-3:] == [b":Q#", b":Td#", b":GU#"]
            permissions["mount-reader"].remove("motion")
            assert call(retained)[0] == call(MOUNT_COMMANDS, body=request)[0] == 403
        finally:
            server.shutdown()
            thread.join()
            server.server_close()
            wanda.cleanup()


def test_home_motion_requires_explicit_current_permission_and_actor_owned_receipts(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LOCAL_MODE", True)
    monkeypatch.setenv("MOCK_MOUNT", "1")
    origin = "https://mount-home.example"
    reader, capturer, operator, other = (f"human:telegram:{index}" for index in range(295, 299))
    cookies = {actor: key * 43 for actor, key in zip((reader, capturer, operator, other), "abcd")}
    identities = {cookie: {"contract": "dm.home-session/v1", "origin": origin, "expires": int(time()) + 600,
                           "actor": {"kind": "human", "ref": actor}} for actor, cookie in cookies.items()}
    monkeypatch.setattr(observation_home, "lookup_identity", lambda _, token: identities.get(token))
    scopes = {"node_id": NODE_ID, "readers": [reader], "capturers": [capturer]}
    authorized = observation_home.create_home_authorizer(origin, **scopes, motion_operators=[operator, other])
    default = observation_home.create_home_authorizer(origin, **scopes)
    with pytest.raises(ValueError, match="motion grant"):
        observation_home.create_home_authorizer(origin, **scopes, motion_operators=["being:mount"])

    port = FixturePort()
    with closing(selected_mount(tmp_path / "journal", port, lambda *_: True)) as mount:
        captures = tmp_path / "captures"
        captures.mkdir()
        wanda, app = create_fixture(captures, authorize=authorized, motion=mount)
        client = app.test_client()
        mount.confirm_local_home(lambda _: True)
        request = command(mount, "home-slew", "slew", target={"id": "fixed-field"})
        headers = {"Origin": origin, "Sec-Fetch-Site": "same-origin"}
        retained = MOUNT_COMMANDS + "?operation_id=home-slew"
        try:
            assert client.post(MOUNT_COMMANDS, json=request, headers=headers).status_code == 401
            for actor in (reader, capturer):
                client.set_cookie(observation_home.COOKIE, cookies[actor])
                assert client.post(MOUNT_COMMANDS, json=request, headers=headers).status_code == 403
                assert client.get(retained).status_code == 403
            client.set_cookie(observation_home.COOKIE, cookies[operator])
            assert client.get(MOUNT_STATUS).status_code == 403
            with app.test_request_context(MOUNT_COMMANDS, method="POST", headers={
                **headers, "Cookie": f"{observation_home.COOKIE}={cookies[operator]}",
            }):
                assert default(incoming, NODE_ID, "motion").allowed is False
                assert authorized(incoming, "another-node", "motion").allowed is False
            for refused in ({}, {**headers, "Origin": "https://other-home.example"},
                            {**headers, "Sec-Fetch-Site": "same-site"}, {**headers, "Sec-Fetch-Site": "cross-site"}):
                assert client.post(MOUNT_COMMANDS, json=request, headers=refused).status_code == 403
            assert b":MS#" not in port.sent

            accepted = client.post(MOUNT_COMMANDS, json=request, headers=headers)
            assert accepted.status_code == 201
            receipt = accepted.get_json()["data"]
            assert receipt["provenance"] == "simulated"
            assert client.get(retained).get_json()["data"]["receipt"] == receipt
            assert client.head(retained).headers["Cache-Control"] == "private, no-store"
            assert client.post(MOUNT_COMMANDS, json=request, headers=headers).status_code == 200
            client.set_cookie(observation_home.COOKIE, cookies[other])
            assert client.get(retained).status_code == 404
            client.set_cookie(observation_home.COOKIE, cookies[operator])
            identities[cookies[operator]]["expires"] = 0
            assert client.get(retained).status_code == 401
            assert client.post(MOUNT_COMMANDS, json=request, headers=headers).status_code == 401
            assert port.sent.count(b":MS#") == 1
        finally:
            wanda.cleanup()


CRASH_AFTER_WIRE_ACK = """
import json
import os
from pathlib import Path
import sys

from tests.test_onstepx_command_fixture import ACTOR, FixturePort, command, selected_mount

journal, witness = map(Path, sys.argv[1:])
port = FixturePort()
mount = selected_mount(journal, port, lambda *_: True)
mount.confirm_local_home(lambda _: True)
request = command(mount, "interrupted-goto", "slew", target={"id": "fixed-field"})

def crash_after_effect(key, receipt):
    assert mount._journal.lookup(key)[1] == "pending"
    with witness.open("x") as stream:
        json.dump({"request": request, "ack": receipt["wire_ack"], "sends": port.sent.count(b":MS#")}, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os._exit(73)

mount._journal.remember_acceptance = crash_after_effect
mount.command(ACTOR, request)
"""


def test_serial_command_process_loss_is_fenced_until_local_recovery(tmp_path):
    journal, witness = tmp_path / "journal", tmp_path / "effect.json"
    result = subprocess.run(
        [sys.executable, "-c", CRASH_AFTER_WIRE_ACK, str(journal), str(witness)],
        text=True, capture_output=True, timeout=10,
    )
    assert result.returncode == 73, result.stderr
    effect = json.loads(witness.read_bytes())
    assert effect["sends"] == 1 and effect["ack"]["controller_status"]["goto_active"]
    request = effect["request"]

    port = FixturePort(SLEWING)
    with closing(selected_mount(journal, port, lambda *_: True)) as mount:
        status = mount.status()
        assert status["recovery_required"] and not status["locally_armed"] and status["controller_status"]["goto_active"]
        retained = mount.command_status(NODE_ID, ACTOR, request["operation_id"])
        assert retained["state"] == "outcome_uncertain" and retained["receipt"] is None
        wire = port.sent.copy()
        with pytest.raises(MotionConflict) as error:
            mount.command(ACTOR, request)
        assert error.value.code == "MOTION_OUTCOME_UNCERTAIN" and port.sent == wire
        with pytest.raises(MotionConflict) as error:
            mount.command(ACTOR, command(mount, "pending-track", "track"))
        assert error.value.code == "MOTION_RECOVERY_REQUIRED" and b":Te#" not in port.sent
        stop = command(mount, "recovery-stop", "stop")
        receipt, created = mount.command(ACTOR, stop)
        assert created and receipt["wire_ack"]["controller_idle_reported"]
        with pytest.raises(MotionConflict):
            mount.confirm_local_home(lambda _: True)
        port.responses[b":GU#"] = HOME
        with pytest.raises(MotionConflict):
            mount.confirm_local_home(lambda _: False)
        mount.confirm_local_home(lambda _: True)
        retained = mount.command_status(NODE_ID, ACTOR, request["operation_id"])
        assert retained["state"] == "closed_unverified" and retained["receipt"] is None
        with pytest.raises(MotionConflict) as error:
            mount.command(ACTOR, request)
        assert error.value.code == "MOTION_CLOSED_UNVERIFIED" and b":MS#" not in port.sent
        mount.command(ACTOR, command(mount, "verified-track", "track"))
        assert mount.command(ACTOR, stop) == (receipt, False)
        assert port.sent.count(b":Te#") == port.sent.count(b":Q#") == 1
        assert mount.status()["controller_status"]["tracking"]


def test_fresh_readback_invalidates_stale_admission_and_latches_fault(tmp_path):
    port = FixturePort()
    with closing(selected_mount(tmp_path / "journal", port, lambda *_: True)) as mount:
        mount.confirm_local_home(lambda _: True)
        stale = command(mount, "stale", "slew", target={"id": "fixed-field"})
        port.responses[b":GU#"] = READY
        with pytest.raises(MotionConflict) as error:
            mount.command(ACTOR, stale)
        assert error.value.code == "MOTION_STATE_CHANGED" and b":MS#" not in port.sent
        fresh = command(mount, "fault", "slew", target={"id": "fixed-field"})
        port.responses[b":GU#"] = b"nNpET321#"
        with pytest.raises(MotionConflict) as error:
            mount.command(ACTOR, fresh)
        assert error.value.code == "MOTION_RECOVERY_REQUIRED" and b":MS#" not in port.sent
        port.responses[b":GU#"] = HOME
        assert mount.status()["fault"] == "MOTION_CONTROLLER_FAULT"
        assert not mount.status()["locally_armed"]


def test_lost_serial_ack_is_retained_without_retrying_the_wire(tmp_path):
    port = FixturePort(lose_goto_reply=True)
    with closing(selected_mount(tmp_path / "journal", port, lambda *_: True)) as mount:
        mount.confirm_local_home(lambda _: True)
        request = command(mount, "lost-goto", "slew", target={"id": "fixed-field"})
        for _ in range(2):
            with pytest.raises(MotionConflict) as error:
                mount.command(ACTOR, request)
            assert error.value.code == "MOTION_OUTCOME_UNCERTAIN"
        assert port.sent.count(b":MS#") == 1
        assert mount.status()["controller_status"] is None
        assert mount.command_status(NODE_ID, ACTOR, request["operation_id"])["state"] == "outcome_uncertain"
