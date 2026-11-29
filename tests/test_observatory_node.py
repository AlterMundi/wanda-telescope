from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import math
from pathlib import Path
import sys
from types import SimpleNamespace
from time import time
from unittest.mock import Mock, call

from flask import Flask
import numpy as np
import pytest

from camera.pi_still import save_still_evidence
from dev_tools import check_pi_camera, run_pi_node
from dev_tools.export_pi_observation import export_pi_observation
from dev_tools.measure_fixed_fov import measure_selection
from dev_tools.probe_onstepx import publish_snapshot, read_controller
from dev_tools.run_pi_first_light import REPORT_NAME
from tests.test_fixed_fov import IMAGING, NODE as OPTICS_NODE, surveyed_optics
from tests.test_onstepx_probe import STATIONARY_REPLIES, TestPort
from tests.test_pi_still_evidence import stub_pi_camera
from tests.test_record_pi_dark import dark_request
from tests.test_run_pi_first_light import MODE, NODE as LIGHT_NODE, SOURCE as LIGHT_SOURCE, pi, run
from utils.observation import OBSERVATORY_PREFIX, manifest_bytes
from web import mount_readback, observation_home
from web.mount_readback import MOUNT_READBACK_PATH
from web.observation_capture import CAPTURE_AVAILABILITY_PATH, CAPTURE_PATH, CaptureJournal
from web.observatory_node import attach_observatory, create_configured_observatory


ORIGIN = "https://wanda-home.example"
READ = "human:telegram:100"
CAPTURE = "human:telegram:101"
READER_COOKIE, CAPTURE_COOKIE, OUTSIDER_COOKIE = (character * 43 for character in "abc")
NODE = "wanda-pi-fixture"
SOURCE = {"kind": "physical", "sensor": "test-sensor", "lens": "test-lens", "clock_source": "fixture"}
PROFILE = {
    "exposure_us": 5_000_000, "analogue_gain": 1.25, "exposure_tolerance_us": 1_000,
    "analogue_gain_tolerance": 0.02,
}


class FixturePi:
    source = "pi"
    sensor_model = "test-sensor"

    def __init__(self):
        self.requests = 0

    def capture_file_once(self, filename):
        self.requests += 1
        save_frame(filename, self.requests)
        return True


def save_frame(path, value, *, exposure_us=120_000):
    save_still_evidence(
        path, np.full((16, 8, 3), value * 15, dtype=np.uint8), {"ExposureTime": exposure_us, "AnalogueGain": 1.25},
        "2025-12-03T00:01:02Z", {"fixture_sequence": value},
    )


@pytest.fixture
def selected(tmp_path):
    first = tmp_path / "baseline.jpg"
    save_frame(first, 0)
    bundle = tmp_path / "baseline"
    export_pi_observation(first, bundle, node_id=NODE, source=SOURCE)
    revision = sha256((bundle / "latest.json").read_bytes()).hexdigest()
    path = tmp_path / "config.json"
    settings = {
        "node_id": NODE, "bundle": str(bundle), "revision": revision, "home_origin": ORIGIN,
        "readers": [READ], "capturers": [CAPTURE], "journal": str(tmp_path / "journal"), "source": SOURCE,
    }
    path.write_bytes(manifest_bytes(settings))
    return path, settings


@pytest.fixture
def home(monkeypatch):
    def session(actor, **overrides):
        return {"contract": "dm.home-session/v1", "origin": ORIGIN, "expires": int(time()) + 600,
                "actor": {"kind": "human", "ref": actor}, **overrides}

    identities = {
        READER_COOKIE: session(READ), CAPTURE_COOKIE: session(CAPTURE), OUTSIDER_COOKIE: session("human:telegram:102"),
    }
    client = Mock(side_effect=lambda origin, token: identities.get(token) if origin == ORIGIN else None)
    monkeypatch.setattr(observation_home, "lookup_identity", client)
    return identities, client


def test_bound_node_protects_and_selects_the_exact_saved_frame(selected, home):
    path, settings = selected
    identities, identity_lookup = home
    camera = FixturePi()
    legacy = Flask(__name__)
    legacy.add_url_rule("/api/camera/status", "status", lambda: "local camera endpoint")
    attach_observatory(legacy, create_configured_observatory(path, camera))
    client = legacy.test_client()
    latest_path = OBSERVATORY_PREFIX + "/latest.json"
    assert client.get("/api/camera/status").get_data(as_text=True) == "local camera endpoint"
    assert client.get(latest_path).status_code == 401
    identity_lookup.assert_not_called()

    data = {"node_id": NODE, "request_id": "still-once", "observed_revision": settings["revision"]}
    client.set_cookie("__Host-home", READER_COOKIE)
    assert sha256(client.get(latest_path).data).hexdigest() == settings["revision"]
    assert client.get(CAPTURE_AVAILABILITY_PATH).status_code == 403
    assert client.post(CAPTURE_PATH, json=data, headers={"Origin": ORIGIN}).status_code == 403
    client.set_cookie("__Host-home", CAPTURE_COOKIE)
    assert client.get(latest_path).status_code == 403
    capability = client.get(CAPTURE_AVAILABILITY_PATH)
    assert capability.status_code == 200
    assert capability.get_json()["data"] == {"schema": "wanda.capture-availability/v1", "node_id": NODE}
    assert capability.headers["Cache-Control"] == "private, no-store"
    assert client.post(CAPTURE_PATH, json=data).status_code == 403
    assert client.post(CAPTURE_PATH, json=data, headers={"Origin": "https://other.example"}).status_code == 403
    assert client.post(CAPTURE_PATH, json=data, headers={"Origin": ORIGIN, "Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert camera.requests == 0

    response = client.post(CAPTURE_PATH, json=data, headers={"Origin": ORIGIN})
    assert response.status_code == 201
    receipt = response.get_json()["data"]
    replay = client.post(CAPTURE_PATH, json=data, headers={"Origin": ORIGIN})
    assert replay.status_code == 200 and replay.get_json()["data"] == receipt and camera.requests == 1

    client.set_cookie("__Host-home", READER_COOKIE)
    assert sha256(client.get(latest_path).data).hexdigest() == settings["revision"]
    CaptureJournal(settings["journal"]).select_archive(NODE, receipt["observation_revision"], expected=None, provenance="physical")
    selected = client.get(latest_path)
    assert sha256(selected.data).hexdigest() == receipt["observation_revision"]
    media_path = OBSERVATORY_PREFIX + "/" + selected.get_json()["image"]["path"]
    media = client.get(media_path)
    assert sha256(media.data).hexdigest() == selected.get_json()["image"]["sha256"]
    assert media.headers["Cache-Control"] == "private, no-store"
    del identities[READER_COOKIE]
    assert client.get(media_path, headers={"If-None-Match": media.headers["ETag"]}).status_code == 401
    client.set_cookie("__Host-home", OUTSIDER_COOKIE)
    assert client.get(latest_path).status_code == 403


def test_identity_expiry_wrong_origin_and_being_actor_fail_closed(selected, home):
    path, _ = selected
    identities, _ = home
    client = create_configured_observatory(path, FixturePi()).test_client()
    client.set_cookie("__Host-home", READER_COOKIE)
    latest = OBSERVATORY_PREFIX + "/latest.json"
    identities[READER_COOKIE]["actor"]["kind"] = "being"
    assert client.get(latest).status_code == 403
    identities[READER_COOKIE]["expires"] = 0
    assert client.get(latest).status_code == 401
    identities[READER_COOKIE]["origin"] = "https://wrong-home.example"
    assert client.get(latest).status_code == 503


def test_selection_requires_a_pi_and_matches_baseline_provenance(selected):
    path, settings = selected
    with pytest.raises(ValueError, match="initialized Raspberry Pi"):
        create_configured_observatory(path, object())
    camera = FixturePi()
    camera.sensor_model = "different-sensor"
    with pytest.raises(ValueError, match="opened Pi sensor"):
        create_configured_observatory(path, camera)
    settings["source"] = {**SOURCE, "lens": "unselected-lens"}
    path.write_bytes(manifest_bytes(settings))
    with pytest.raises(ValueError, match="selected optics and image orientation"):
        create_configured_observatory(path, FixturePi())
    settings["source"] = {**SOURCE, "mirrored": "yes"}
    path.write_bytes(manifest_bytes(settings))
    with pytest.raises(ValueError, match="selected optics and image orientation"):
        create_configured_observatory(path, FixturePi())


def test_read_only_binding_does_not_create_or_admit_capture(selected, home):
    path, settings = selected
    settings["capturers"] = []
    path.write_bytes(manifest_bytes(settings))
    client = create_configured_observatory(path, object()).test_client()
    client.set_cookie("__Host-home", READER_COOKIE)
    assert client.get(OBSERVATORY_PREFIX + "/latest.json").status_code == 200
    assert client.get(CAPTURE_AVAILABILITY_PATH).status_code == 404
    assert client.post(CAPTURE_PATH, json={}, headers={"Origin": ORIGIN}).status_code == 404


@pytest.fixture
def mount_selection(selected, tmp_path):
    path, settings = selected
    readback = read_controller(TestPort(STATIONARY_REPLIES), timeout=1, simulated=True, status_bracket=True)
    directory = tmp_path / "mount"
    directory.mkdir(mode=0o700)
    snapshot = directory / "current.json"
    settings["capturers"] = []
    settings["mount_readback"] = {
        "snapshot": str(snapshot), "firmware": readback["firmware"], "provenance": "simulated",
        "max_age_seconds": 60, "assembly_id": "fixture-assembly",
    }
    path.write_bytes(manifest_bytes(settings))
    return path, snapshot, readback


def test_mount_readback_needs_a_current_grant_and_reloads_new_observations(mount_selection, home, monkeypatch):
    path, snapshot, readback = mount_selection
    client = create_configured_observatory(path, object()).test_client()
    read_file = Mock(wraps=mount_readback.read_archive_file)
    monkeypatch.setattr(mount_readback, "read_archive_file", read_file)
    assert client.get(MOUNT_READBACK_PATH).status_code == 401
    client.set_cookie("__Host-home", OUTSIDER_COOKIE)
    assert client.get(MOUNT_READBACK_PATH).status_code == 403
    read_file.assert_not_called()

    client.set_cookie("__Host-home", READER_COOKIE)
    unavailable = client.get(MOUNT_READBACK_PATH)
    assert unavailable.status_code == 503
    assert unavailable.get_json()["code"] == "MOUNT_READBACK_UNAVAILABLE"
    publish_snapshot(snapshot, json.dumps(readback))
    reply = client.get(MOUNT_READBACK_PATH)
    assert reply.status_code == 200 and reply.headers["Cache-Control"] == "private, no-store"
    state = reply.get_json()["data"]
    assert state["readback_sha256"] == sha256(snapshot.read_bytes()).hexdigest()
    assert state["provenance"] == "simulated" and state["assembly_id"] == "fixture-assembly"
    assert not state["mount"]["tracking"] and state["command_enabled"] is False
    assert 0 < state["valid_for_seconds"] <= 60
    assert state["reported_coordinates"] == readback["reported_coordinates"]
    replies = {**STATIONARY_REPLIES, b":GU#": b"NpET320#"}
    next_readback = read_controller(TestPort(replies), timeout=1, simulated=True, status_bracket=True)
    publish_snapshot(snapshot, json.dumps(next_readback))
    later = client.get(MOUNT_READBACK_PATH).get_json()["data"]
    assert later["mount"]["tracking"] and later["readback_sha256"] != state["readback_sha256"]
    headers = {"Origin": ORIGIN}
    assert client.post(MOUNT_READBACK_PATH, headers=headers).status_code == 405
    assert client.post(OBSERVATORY_PREFIX + "/mount/commands", headers=headers).status_code == 404


@pytest.mark.parametrize("case", ("expired", "future", "different_firmware", "changed_flags", "wrong_kind", "unbracketed"))
def test_mount_readback_refuses_unusable_telemetry(mount_selection, home, case):
    path, snapshot, readback = mount_selection
    if case in ("expired", "future"):
        shift = -120 if case == "expired" else 120
        moment = datetime.now(timezone.utc) + timedelta(seconds=shift)
        readback["read_started_at_utc"] = readback["read_at_utc"] = moment.isoformat()
    elif case == "different_firmware":
        readback["firmware"]["pinmap"] = "other controller"
    elif case == "changed_flags":
        readback["mount"]["tracking"] = 0
    elif case == "wrong_kind":
        readback["provenance"] = "controller-reported"
    else:
        del readback["status_bracket"]
    publish_snapshot(snapshot, json.dumps(readback))
    client = create_configured_observatory(path, object()).test_client()
    client.set_cookie("__Host-home", READER_COOKIE)
    response = client.get(MOUNT_READBACK_PATH)
    assert response.status_code == 503
    assert response.get_json()["code"] == "MOUNT_READBACK_UNAVAILABLE"
    assert str(snapshot) not in response.get_data(as_text=True)


def test_capture_profile_requires_a_compatible_startup_measurement(selected):
    path, settings = selected
    for profile, message in (
        (None, "requires an exposure"),
        ({**PROFILE, "analogue_gain_tolerance": float("inf")}, "positive controls"),
        (PROFILE, "startup observation does not verify"),
    ):
        settings["capture_profile"] = profile
        path.write_text(json.dumps(settings), encoding="utf-8")
        with pytest.raises(ValueError, match=message):
            create_configured_observatory(path, FixturePi())


@pytest.mark.parametrize(("exposure_limit", "metadata", "expected"), [
    (6_000_000, {"ExposureTime": 4_999_200, "AnalogueGain": 1.24}, "completed"),
    (4_500_000, {}, "profile_unavailable"),
    (6_000_000, {"ExposureTime": 5_000_000, "AnalogueGain": 1.1}, "profile_readback_failed"),
    (6_000_000, {"AnalogueGain": 1.25}, "profile_readback_failed"),
])
def test_profiled_remote_capture_uses_and_verifies_its_own_controls(
    exposure_limit, metadata, expected, tmp_path, selected, home, monkeypatch,
):
    path, settings = selected
    jpeg = tmp_path / "long-still.jpg"
    save_frame(jpeg, 4, exposure_us=PROFILE["exposure_us"])
    bundle = tmp_path / "long-baseline"
    export_pi_observation(jpeg, bundle, node_id=NODE, source=SOURCE)
    revision = sha256((bundle / "latest.json").read_bytes()).hexdigest()
    settings.update(bundle=str(bundle), revision=revision, capture_profile=PROFILE)
    path.write_bytes(manifest_bytes(settings))

    camera = stub_pi_camera(monkeypatch, clock=SimpleNamespace(
        sleep=lambda _: pytest.fail("Long exposure should start with the first eligible frame"),
        monotonic_ns=lambda: 123, time_ns=lambda: 1_765_000_000_000_000_000,
    ))(capture_dir=tmp_path)
    camera.camera = hardware = Mock()
    hardware.camera_properties = {"Model": SOURCE["sensor"]}
    hardware.camera_controls = {
        "AeEnable": (False, True, True), "ExposureTime": (100, 6_000_000, 100),
        "AnalogueGain": (1.0, 8.0, 1.0),
    }
    still = {"controls": {"FrameDurationLimits": (100, exposure_limit)}}
    preview = {"controls": {"FrameDurationLimits": (100, 100_000)}}
    hardware.create_still_configuration.return_value = still
    hardware.create_preview_configuration.return_value = preview
    frame = hardware.capture_request.return_value
    frame.make_array.return_value = np.full((16, 8, 3), 57, dtype=np.uint8)
    frame.get_metadata.return_value = metadata
    camera.exposure_mode = "auto"
    camera.exposure_us, camera.gain = 80_000, 2.0
    camera.started = True

    client = create_configured_observatory(path, camera).test_client()
    client.set_cookie("__Host-home", CAPTURE_COOKIE)
    headers = {"Origin": ORIGIN}
    data = {"node_id": NODE, "request_id": "protected-night-still", "observed_revision": revision}
    response = client.post(CAPTURE_PATH, json=data, headers=headers)
    status = client.get(CAPTURE_PATH, query_string={"request_id": data["request_id"], "observed_revision": revision})
    assert status.get_json()["data"]["state"] == expected
    restarted = create_configured_observatory(path, camera).test_client()
    restarted.set_cookie("__Host-home", CAPTURE_COOKIE)
    replay = restarted.post(CAPTURE_PATH, json=data, headers=headers)
    assert replay.get_json() == response.get_json()
    if expected == "profile_unavailable":
        hardware.capture_request.assert_not_called()
    else:
        hardware.assert_has_calls([
            call.configure(still),
            call.set_controls({"AeEnable": False, "ExposureTime": 5_000_000, "AnalogueGain": 1.25}),
            call.start(),
            call.capture_request(flush=123),
        ])
        hardware.capture_request.assert_called_once()
        frame.release.assert_called_once_with()
        evidence_path, = list((tmp_path / "journal").glob("*/.wanda-frame-capture.jpg.json"))
        evidence = json.loads(evidence_path.read_bytes())
        assert evidence["requested"] == {"exposure_mode": "manual", **PROFILE}
    hardware.set_controls.assert_called_with({"AeEnable": True})
    assert (camera.exposure_mode, camera.exposure_us, camera.gain, camera.started) == ("auto", 80_000, 2.0, True)

    if expected == "completed":
        assert response.status_code == 201 and replay.status_code == 200
        receipt = response.get_json()["data"]
        journal = CaptureJournal(settings["journal"])
        journal.select_archive(NODE, receipt["observation_revision"], expected=None, provenance="physical")
        client.set_cookie("__Host-home", READER_COOKIE)
        manifest = client.get(OBSERVATORY_PREFIX + "/latest.json").get_json()
        assert manifest["exposure_us"] == metadata["ExposureTime"]
        assert manifest["analogue_gain"] == metadata["AnalogueGain"]
    else:
        assert response.status_code == replay.status_code == 409
        assert response.get_json()["code"] == "CAPTURE_" + expected.upper()
        assert CaptureJournal(settings["journal"]).pending(NODE) == []
        assert not list((tmp_path / "journal").glob("*/observation/latest.json"))


def test_protected_capture_preserves_the_qualified_coverage_reference(tmp_path, surveyed_optics, home):
    coverage, source = surveyed_optics
    bundle = tmp_path / "baseline"
    export_pi_observation(tmp_path / "bare.jpg", bundle, node_id=OPTICS_NODE, source=source)
    revision = sha256((bundle / "latest.json").read_bytes()).hexdigest()
    path = tmp_path / "config.json"
    settings = {
        "node_id": OPTICS_NODE, "bundle": str(bundle), "revision": revision, "home_origin": ORIGIN,
        "readers": [READ], "capturers": [CAPTURE], "journal": str(tmp_path / "journal"), "source": source,
    }

    class OpticalPi(FixturePi):
        sensor_model = IMAGING["sensor_model"]
        selected_still_mode = (*IMAGING["sensor_output_size_px"], IMAGING["sensor_bit_depth"])

        def capture_file_once(self, filename):
            self.requests += 1
            save_still_evidence(filename, np.zeros((280, 320, 3), dtype=np.uint8), {}, "2025-01-03T00:00:00Z", {}, imaging=IMAGING)
            return True

    camera = OpticalPi()
    manual = {key: value for key, value in source.items() if key != "coverage_report"}
    path.write_bytes(manifest_bytes({**settings, "source": {**manual, "field_of_view": coverage["field_of_view"]}}))
    with pytest.raises(ValueError, match="pin the same coverage report"):
        create_configured_observatory(path, camera)
    path.write_bytes(manifest_bytes(settings))
    camera.selected_still_mode = (24, 12, 10)
    with pytest.raises(ValueError, match="verify the selected Pi still mode"):
        create_configured_observatory(path, camera)
    camera.selected_still_mode = OpticalPi.selected_still_mode
    client = create_configured_observatory(path, camera).test_client()
    client.set_cookie("__Host-home", CAPTURE_COOKIE)
    data = {"node_id": OPTICS_NODE, "request_id": "surveyed-shutter", "observed_revision": revision}
    result = client.post(CAPTURE_PATH, json=data, headers={"Origin": ORIGIN})
    assert result.status_code == 201 and camera.requests == 1
    receipt = result.get_json()["data"]
    CaptureJournal(settings["journal"]).select_archive(OPTICS_NODE, receipt["observation_revision"], expected=None, provenance="physical")
    client.set_cookie("__Host-home", READER_COOKIE)
    frame = client.get(OBSERVATORY_PREFIX + "/latest.json").get_json()
    assert frame["capture_id"] == receipt["capture_id"]
    assert frame["provenance"]["coverage_report_sha256"] == source["coverage_report"]["sha256"]
    assert frame["field_of_view"] == coverage["field_of_view"]
    baseline = json.loads((bundle / "latest.json").read_bytes())
    assert frame["orientation"]["horizon_samples"] == baseline["orientation"]["horizon_samples"]


@pytest.fixture
def qualified_light(tmp_path, pi):
    backend, hardware = pi
    night, report = run(tmp_path, pi, camera_factory=lambda directory: backend(str(directory), still_mode=MODE))
    light = report["frames"][1]
    assert report["session_verified"]
    camera = backend(str(tmp_path), still_mode=MODE)
    camera.initialize()
    config = tmp_path / "first-light-config.json"
    settings = {
        "node_id": LIGHT_NODE, "bundle": str(night / light["bundle"]), "revision": light["manifest_sha256"],
        "home_origin": ORIGIN, "readers": [READ], "capturers": [CAPTURE], "source": LIGHT_SOURCE,
        "journal": str(tmp_path / "qualified-journal"),
        "first_light": {
            "run": str(night), "capture_id": light["capture_id"], "report_sha256": sha256((night / REPORT_NAME).read_bytes()).hexdigest(),
        },
    }
    config.write_bytes(manifest_bytes(settings))
    return config, settings, camera, hardware, light


@pytest.mark.parametrize(("check_only", "driver_change"), [
    (True, None), (False, None), (False, "frame_ceiling"), (False, "gain_ceiling"), (False, "negotiated_mode"),
])
def test_fixed_pi_launcher_verifies_the_exact_first_light_device_before_exec(
    qualified_light, monkeypatch, capsys, check_only, driver_change,
):
    path, settings, camera, hardware, light = qualified_light
    runtime = {"system_imports_pass": True, "rpicam_still": "/usr/bin/rpicam-still"}
    monkeypatch.setattr(run_pi_node, "report_runtime", Mock(return_value=runtime))
    raw = b"""Available cameras
0 : stub-sensor [24x12 12-bit] (/fixture/csi-1)
1 : stub-sensor [24x12 12-bit] (/fixture/csi-0)
    Modes: 'SRGGB12_CSI2P' : 24x12 [30.00 fps - (0, 0)/96x48 crop]
"""
    native = check_pi_camera.NativeInventory(runtime["rpicam_still"], raw, b"", "exited", 0)
    monkeypatch.setattr(check_pi_camera, "capture_inventory", Mock(return_value=native))
    monkeypatch.setitem(sys.modules, "camera.implementations.pi_camera", SimpleNamespace(PiCamera=type(camera)))
    monkeypatch.delenv("WANDA_PI_CAMERA_ID", raising=False)
    monkeypatch.delenv("WANDA_PI_STILL_MODE", raising=False)
    monkeypatch.delenv("WANDA_CAMERA_INDEX", raising=False)
    monkeypatch.delenv("MOCK_CAMERA", raising=False)
    monkeypatch.setenv("WANDA_LOCAL", "0")
    monkeypatch.setenv("MOCK_MOUNT", "0")
    monkeypatch.setattr(sys, "argv", ["run_pi_node", str(path), "--port", "5511", *(["--check"] if check_only else [])])
    execute = Mock()
    monkeypatch.setattr(run_pi_node.os, "execve", execute)
    monkeypatch.setattr(run_pi_node.os, "chdir", Mock())

    frame_ceiling, gain_ceiling = 30_000_000, 8.0
    if driver_change == "frame_ceiling":
        frame_ceiling = light["exposure_us"] - 1_000
        hardware.create_still_configuration.return_value["controls"]["FrameDurationLimits"] = (100, frame_ceiling)
    elif driver_change == "gain_ceiling":
        gain_ceiling = 1.125
        hardware.camera_controls["AnalogueGain"] = (1.0, gain_ceiling, 1.0)
    elif driver_change == "negotiated_mode":
        supported = hardware.camera_configuration.return_value
        incompatible = {**supported, "sensor": {**supported["sensor"], "bit_depth": 10}}
        hardware.camera_configuration.side_effect = [supported, incompatible]
    start_count = hardware.start.call_count
    close_count = hardware.close.call_count

    status = run_pi_node.main()

    result = json.loads(capsys.readouterr().out)
    assert result["preflight_pass"] is (driver_change is None)
    assert result["archive_revision"] == settings["revision"]
    assert result["listen"] == {"host": "127.0.0.1", "port": 5511}
    assert result["camera"] == {"camera_id": "/fixture/csi-0", "sensor": "stub-sensor", "still_mode": list(MODE),
                                "listing_sha256": sha256(raw).hexdigest()}
    if driver_change == "negotiated_mode":
        assert "different from the native selection" in result["error"]
        assert "wanda_configuration" not in result
    else:
        assert result["wanda_configuration"]["negotiated_still_mode"] == list(MODE)
        profile = result["wanda_configuration"]["manual_profile"]
        assert profile["configured_frame_ceiling_us"] == frame_ceiling
        assert profile["applicable"] is (driver_change is None)
        assert profile["planned_controls"] == {"AeEnable": False, "ExposureTime": min(light["exposure_us"], frame_ceiling),
                                               "AnalogueGain": min(light["analogue_gain"], gain_ceiling)}
        if driver_change is not None:
            assert "cannot apply the protected exposure and gain profile" in result["error"]
    if driver_change is not None:
        assert status == 2
        execute.assert_not_called()
    elif check_only:
        assert status == 0
        execute.assert_not_called()
    else:
        binary, argv, environment = execute.call_args.args
        assert binary == sys.executable and argv == [sys.executable, "-Es", "main.py"]
        assert {name: environment[name] for name in (
            "WANDA_LOCAL", "MOCK_MOUNT", "WANDA_PORT", "WANDA_PI_STILL_MODE", "WANDA_PI_CAMERA_ID", "WANDA_OBSERVATORY_CONFIG",
        )} == {"WANDA_LOCAL": "1", "MOCK_MOUNT": "1", "WANDA_PORT": "5511", "WANDA_PI_STILL_MODE": "24:12:12",
               "WANDA_PI_CAMERA_ID": "/fixture/csi-0", "WANDA_OBSERVATORY_CONFIG": str(path)}
    assert hardware.start.call_count == start_count and hardware.capture_request.call_count == 2
    assert hardware.close.call_count == close_count + 1
    assert not (path.parent / "qualified-journal").exists()


@pytest.mark.parametrize(("case", "message"), [
    ("binary", "selected OS dependencies"), ("camera", "pinned first-light run"), ("archive", "selected revision"),
    ("lens", "selected optics and image orientation"), ("profile", "measured first-light exposure and gain"),
    ("journal", "journal directory must be private"),
])
def test_fixed_pi_launcher_reports_preflight_failure_before_probing_or_exec(qualified_light, monkeypatch, capsys, case, message):
    path, settings, camera, hardware, light = qualified_light
    monkeypatch.setattr(run_pi_node, "report_runtime", Mock(return_value={
        "system_imports_pass": True, "rpicam_still": None if case == "binary" else "/usr/bin/rpicam-still",
    }))
    monkeypatch.delenv("WANDA_CAMERA_INDEX", raising=False)
    monkeypatch.delenv("MOCK_CAMERA", raising=False)
    monkeypatch.delenv("WANDA_PI_STILL_MODE", raising=False)
    monkeypatch.setenv("WANDA_PI_CAMERA_ID", "/fixture/another-camera" if case == "camera" else "/fixture/csi-0")
    monkeypatch.setattr(sys, "argv", ["run_pi_node", str(path), "--check"])
    if case == "archive":
        settings["revision"] = "0" * 64
    elif case == "lens":
        settings["source"] = {**settings["source"], "lens": "another-lens"}
    elif case == "profile":
        settings["capture_profile"] = {**PROFILE, "exposure_us": light["exposure_us"] + 100,
                                       "analogue_gain": light["analogue_gain"]}
    elif case == "journal":
        journal = Path(settings["journal"])
        journal.mkdir()
        journal.chmod(0o755)
    path.write_bytes(manifest_bytes(settings))
    native = Mock()
    execute = Mock()
    monkeypatch.setattr(check_pi_camera, "capture_inventory", native)
    monkeypatch.setattr(run_pi_node.os, "execve", execute)
    assert run_pi_node.main() == 2
    result = json.loads(capsys.readouterr().out)
    assert result["preflight_pass"] is False and message in result["error"]
    native.assert_not_called()
    execute.assert_not_called()
    if case in ("lens", "profile", "journal"):
        with pytest.raises(ValueError, match=message):
            create_configured_observatory(path, camera)
    assert hardware.capture_request.call_count == 2
    assert not (Path(settings["journal"]) / "requests.sqlite").exists()


@pytest.mark.parametrize(("exit_code", "message"), [
    (0, "No native camera inventory found"), (1, "enumeration did not complete successfully"),
])
def test_fixed_pi_launcher_preserves_native_output_when_no_camera_can_be_selected(
    selected, monkeypatch, capsys, exit_code, message,
):
    path, _ = selected
    monkeypatch.setattr(sys, "argv", ["run_pi_node", str(path), "--check"])
    monkeypatch.setattr(run_pi_node, "report_runtime", Mock(return_value={
        "system_imports_pass": True, "rpicam_still": "/usr/bin/rpicam-still",
    }))
    for option in ("WANDA_CAMERA_INDEX", "MOCK_CAMERA", "WANDA_PI_CAMERA_ID", "WANDA_PI_STILL_MODE"):
        monkeypatch.delenv(option, raising=False)
    stdout, stderr = b"No cameras available!\n", b"Could not open any dmaHeap device\n"
    native = check_pi_camera.NativeInventory("/usr/bin/rpicam-still", stdout, stderr, "exited", exit_code)
    monkeypatch.setattr(check_pi_camera, "capture_inventory", Mock(return_value=native))
    execute = Mock()
    monkeypatch.setattr(run_pi_node.os, "execve", execute)

    assert run_pi_node.main() == 2
    result = json.loads(capsys.readouterr().out)
    assert result["preflight_pass"] is False and message in result["error"]
    assert result["native_inventory"]["exit_code"] == exit_code
    assert result["native_inventory"]["stdout"] == stdout.decode()
    assert result["native_inventory"]["stderr"] == stderr.decode()
    execute.assert_not_called()


@pytest.fixture
def surveyed_first_light(tmp_path, pi):
    source = {key: value for key, value in LIGHT_SOURCE.items() if key != "field_of_view"}
    source.update(optics_setup_id="first-night-optics", fixed_pose_id="first-night-pose", optical_assembly="enclosed")
    backend, hardware = pi
    hardware.camera_controls.update(AfMode=(0, 2, 0), LensPosition=(0.0, 8.0, 1.0))
    frames = list(hardware.capture_request.side_effect)
    for frame in frames:
        frame.get_metadata.return_value["LensPosition"] = 0.0
    hardware.capture_request.side_effect = frames
    night, report = run(tmp_path, pi, source=source, focus_dioptres=0.0,
                        camera_factory=lambda directory: backend(str(directory), still_mode=MODE))
    selected = report["frames"][1]
    original_bundle = night / selected["bundle"]
    original_manifest = (original_bundle / "latest.json").read_bytes()
    original = json.loads(original_manifest)
    assert original["field_of_view"] is None and report["session_verified"]
    assert original["lens_position_dioptres"] == selected["lens_position_dioptres"] == 0.0
    sky = night / "first-light/image_0002.jpg"

    calibration_jpeg = tmp_path / "calibration.jpg"
    pixels = np.zeros((12, 24, 3), dtype=np.uint8)
    center = [11.5, 5.5]
    rays = []
    for bearing in range(0, 360, 45):
        angle = math.radians(bearing)
        xy = [center[0] + 4 * math.cos(angle), center[1] + 4 * math.sin(angle)]
        pixels[round(xy[1]), round(xy[0])] = 255
        rays.append({"bearing_deg": bearing, "visible_xy": xy, "horizon_xy": xy,
                     "visible_altitude_deg": 0, "outside_altitude_deg": -2})
    save_still_evidence(calibration_jpeg, pixels, {"ExposureTime": 10_000, "AnalogueGain": 1.0, "LensPosition": 0.0},
                        "2026-01-02T00:00:00Z", {}, imaging=original["pi_imaging"])
    calibration = tmp_path / "calibration-bundle"
    export_pi_observation(calibration_jpeg, calibration, node_id=LIGHT_NODE, source=source)
    survey = measure_selection(tmp_path, {
        "node_id": LIGHT_NODE, "provenance": "physical", "optics_setup_id": source["optics_setup_id"],
        "fixed_pose_id": source["fixed_pose_id"], "assembly": "enclosed", "survey_method": "Scripted angular fixture",
        "bundle": calibration.name, "manifest_sha256": sha256((calibration / "latest.json").read_bytes()).hexdigest(),
        "zenith_xy": center, "cross_ray_tolerance_px": 0.25, "altitude_uncertainty_deg": 0.25, "rays": rays,
    })
    raw = manifest_bytes(survey)
    coverage = tmp_path / "coverage.json"
    coverage.write_bytes(raw)
    source["coverage_report"] = {"path": str(coverage), "sha256": sha256(raw).hexdigest()}
    archive = tmp_path / "surveyed-archive"
    observation = export_pi_observation(sky, archive, node_id=LIGHT_NODE, session_id=report["session_id"], source=source)
    startup = (archive / "latest.json").read_bytes()
    assert observation["capture_id"] == selected["capture_id"]
    assert observation["field_of_view"] == survey["field_of_view"]
    assert (archive / observation["image"]["path"]).read_bytes() == sky.read_bytes()
    config = tmp_path / "surveyed-config.json"
    settings = {"node_id": LIGHT_NODE, "bundle": str(archive), "revision": sha256(startup).hexdigest(),
                "home_origin": ORIGIN, "readers": [READ], "capturers": [CAPTURE], "source": source,
                "journal": str(tmp_path / "surveyed-journal"), "first_light": {
                    "run": str(night), "capture_id": selected["capture_id"],
                    "report_sha256": sha256((night / REPORT_NAME).read_bytes()).hexdigest(),
                }}
    config.write_bytes(manifest_bytes(settings))
    camera = backend(str(tmp_path), still_mode=MODE)
    camera.initialize()
    return config, settings, camera, hardware, original_manifest, original_bundle


@pytest.mark.parametrize("focus_supported", (True, False))
def test_later_survey_qualifies_the_original_night_frame_for_protected_capture(surveyed_first_light, home, monkeypatch,
                                                                            focus_supported):
    path, settings, camera, hardware, original, original_bundle = surveyed_first_light
    raw = (b"Available cameras\n0 : stub-sensor [24x12 12-bit] (/fixture/csi-0)\n"
           b"    Modes: 'SRGGB12_CSI2P' : 24x12 [30.00 fps - (0, 0)/96x48 crop]\n")
    monkeypatch.setattr(check_pi_camera, "capture_inventory", lambda: check_pi_camera.NativeInventory(
        "/usr/bin/rpicam-still", raw, b"", "exited", 0,
    ))
    monkeypatch.setitem(sys.modules, "camera.implementations.pi_camera", SimpleNamespace(PiCamera=type(camera)))
    if not focus_supported:
        hardware.camera_controls["LensPosition"] = (0.5, 8.0, 1.0)
    before_probe = len(hardware.set_controls.call_args_list)
    environment, readiness = {}, {}
    if focus_supported:
        assert run_pi_node.check_selection(path, environment, readiness) == "/fixture/csi-0"
    else:
        with pytest.raises(ValueError, match="cannot apply the protected focus position"):
            run_pi_node.check_selection(path, environment, readiness)
    assert readiness["wanda_configuration"]["manual_focus"] == {
        "requested_lens_position_dioptres": 0.0, "applicable": focus_supported,
    }
    assert all("LensPosition" not in args.args[0] for args in hardware.set_controls.call_args_list[before_probe:])
    assert environment["WANDA_PI_STILL_MODE"] == "24:12:12"
    assert readiness["archive_revision"] == settings["revision"]
    assert not (path.parent / "surveyed-journal").exists()
    if not focus_supported:
        return

    client = create_configured_observatory(path, camera).test_client()
    client.set_cookie("__Host-home", READER_COOKIE)
    selected = client.get(OBSERVATORY_PREFIX + "/latest.json")
    assert selected.status_code == 200 and sha256(selected.data).hexdigest() == settings["revision"]
    startup = selected.get_json()
    assert startup["field_of_view"]["horizontal_deg"] == 179.5
    assert startup["orientation"]["horizon_samples"]["zenith_xy_px"] == [11.5, 5.5]
    assert startup["image"]["sha256"] == json.loads(original)["image"]["sha256"]
    assert startup["capture_id"] == json.loads(original)["capture_id"]
    assert startup["lens_position_dioptres"] == 0.0
    assert (original_bundle / "latest.json").read_bytes() == original
    assert sha256((path.parent / "run" / REPORT_NAME).read_bytes()).hexdigest() == settings["first_light"]["report_sha256"]

    preview = {"main": {"size": (24, 12)}, "controls": {"FrameDurationLimits": (100, 100_000)}}
    hardware.create_preview_configuration.return_value = preview
    camera.start()
    frame = dark_request(hardware, LensPosition=0.0)
    before_still = len(hardware.method_calls)
    client.set_cookie("__Host-home", CAPTURE_COOKIE)
    capture = client.post(CAPTURE_PATH, json={"node_id": LIGHT_NODE, "request_id": "post-survey",
                            "observed_revision": settings["revision"]}, headers={"Origin": ORIGIN})
    assert capture.status_code == 201
    assert hardware.capture_request.call_count == 3
    during_still = hardware.method_calls[before_still:]
    focus_control = call.set_controls({"AfMode": 0, "LensPosition": 0.0})
    assert during_still.count(focus_control) == 1
    assert during_still.index(focus_control) < during_still.index(call.start()) < during_still.index(call.configure(preview))
    assert camera.started
    frame.release.assert_called_once_with()
    receipt = capture.get_json()["data"]
    journal = CaptureJournal(settings["journal"])
    journal.select_archive(LIGHT_NODE, receipt["observation_revision"], expected=None, provenance="physical")
    client.set_cookie("__Host-home", READER_COOKIE)
    repeated = client.get(OBSERVATORY_PREFIX + "/latest.json").get_json()
    assert repeated["exposure_us"] == startup["exposure_us"] and repeated["analogue_gain"] == startup["analogue_gain"]
    assert repeated["field_of_view"] == startup["field_of_view"]
    assert repeated["lens_position_dioptres"] == startup["lens_position_dioptres"]


@pytest.mark.parametrize("reported_position", (None, 0.5))
def test_protected_capture_keeps_the_frame_but_refuses_a_focus_mismatch(surveyed_first_light, home, reported_position):
    path, settings, camera, hardware, _, _ = surveyed_first_light
    frame = dark_request(hardware, LensPosition=reported_position)
    client = create_configured_observatory(path, camera).test_client()
    client.set_cookie("__Host-home", CAPTURE_COOKIE)
    result = client.post(CAPTURE_PATH, json={"node_id": LIGHT_NODE, "request_id": "focus-check",
                         "observed_revision": settings["revision"]}, headers={"Origin": ORIGIN})

    assert result.status_code == 409 and result.get_json()["code"] == "CAPTURE_OPTICS_READBACK_FAILED"
    frame.release.assert_called_once_with()
    journal = Path(settings["journal"])
    saved, = journal.glob("*/.wanda-frame-capture.jpg.json")
    assert saved.with_name("capture.jpg").is_file()
    evidence = json.loads(saved.read_bytes())
    assert evidence["requested_lens_position_dioptres"] == 0.0
    assert evidence.get("lens_position_dioptres") == reported_position
    assert not list(journal.glob("*/observation/latest.json"))


def test_protected_capture_rejects_an_optical_assembly_change(surveyed_first_light):
    path, settings, camera, hardware, _, _ = surveyed_first_light
    settings["source"]["optical_assembly"] = "bare"
    path.write_bytes(manifest_bytes(settings))

    with pytest.raises(ValueError, match="selected optics and image orientation"):
        create_configured_observatory(path, camera)

    assert hardware.capture_request.call_count == 2
    assert not Path(settings["journal"]).exists()


def test_surveyed_first_light_rejects_an_unrelated_manifest_change(surveyed_first_light):
    path, settings, camera, hardware, _, _ = surveyed_first_light
    manifest = path.parent / "surveyed-archive/latest.json"
    changed = json.loads(manifest.read_bytes())
    changed["completed_at_utc"] = "2025-12-30T00:00:00Z"
    raw = manifest_bytes(changed)
    manifest.write_bytes(raw)
    settings["revision"] = sha256(raw).hexdigest()
    path.write_bytes(manifest_bytes(settings))
    with pytest.raises(ValueError, match="only the selected survey applied"):
        create_configured_observatory(path, camera)
    assert hardware.capture_request.call_count == 2
    assert not (path.parent / "surveyed-journal").exists()


@pytest.mark.parametrize("mismatch", (None, "crop", "missing_crop", "dimensions"))
def test_remote_still_matches_the_exact_first_light_frame(qualified_light, home, mismatch):
    path, settings, camera, hardware, light = qualified_light
    changes = {"crop": (4, 0, 92, 48), "missing_crop": None}
    frame = dark_request(hardware, **({"ScalerCrop": changes[mismatch]} if mismatch in changes else {}))
    frame.make_array.return_value = np.full((12, 22 if mismatch == "dimensions" else 24, 3), 61, dtype=np.uint8)
    client = create_configured_observatory(path, camera).test_client()
    client.set_cookie("__Host-home", CAPTURE_COOKIE)
    body = {"node_id": LIGHT_NODE, "request_id": "repeat-first-light", "observed_revision": settings["revision"]}
    headers = {"Origin": ORIGIN}
    response = client.post(CAPTURE_PATH, json=body, headers=headers)

    restarted = create_configured_observatory(path, camera).test_client()
    restarted.set_cookie("__Host-home", CAPTURE_COOKIE)
    replay = restarted.post(CAPTURE_PATH, json=body, headers=headers)
    status = restarted.get(CAPTURE_PATH, query_string={
        "request_id": body["request_id"], "observed_revision": body["observed_revision"],
    }).get_json()["data"]
    assert response.get_json() == replay.get_json()
    assert hardware.capture_request.call_count == 3
    frame.release.assert_called_once_with()
    journal_path = path.parent / "qualified-journal"
    journal = CaptureJournal(journal_path)
    assert journal.pending(LIGHT_NODE) == []
    private_record, = journal_path.glob("*/.wanda-frame-capture.jpg.json")
    evidence = json.loads(private_record.read_bytes())
    assert evidence["requested"]["exposure_us"] == light["exposure_us"]
    assert evidence["requested"]["analogue_gain"] == light["analogue_gain"]
    if mismatch is None:
        assert (response.status_code, replay.status_code, status["state"]) == (201, 200, "completed")
        receipt = response.get_json()["data"]
        journal.select_archive(LIGHT_NODE, receipt["observation_revision"], expected=None, provenance="physical")
        client.set_cookie("__Host-home", READER_COOKIE)
        observation = client.get(OBSERVATORY_PREFIX + "/latest.json").get_json()
        assert observation["pi_imaging"] == light["pi_imaging"]
        assert observation["field_of_view"] == LIGHT_SOURCE["field_of_view"]
    else:
        assert (response.status_code, replay.status_code, status["state"]) == (409, 409, "optics_readback_failed")
        assert response.get_json()["code"] == "CAPTURE_OPTICS_READBACK_FAILED"
        assert private_record.with_name("capture.jpg").is_file()
        assert not list(journal_path.glob("*/observation/latest.json"))
        assert journal.selected_archive(LIGHT_NODE) is None


@pytest.mark.parametrize(("case", "message"), [
    ("digest", "report does not match the selected SHA-256"),
    ("different_frame", "match the startup observation"),
    ("camera_id", "opened Pi camera ID"),
    ("implicit_mode", "exact still mode"),
    ("shifted_setpoint", "measured first-light exposure and gain"),
    ("unverified_clock", "did not pass its requested clock check"),
    ("unverified_gain", "did not verify the requested analogue gain"),
    ("unverified_focus", "did not verify the requested focus position"),
])
def test_incompatible_first_light_binding_does_not_open_a_remote_capture_journal(qualified_light, case, message):
    path, settings, camera, hardware, light = qualified_light
    if case == "digest":
        settings["first_light"]["report_sha256"] = "1" * 64
    elif case == "different_frame":
        report = json.loads((path.parent / "run" / REPORT_NAME).read_bytes())
        settings["first_light"]["capture_id"] = report["frames"][0]["capture_id"]
    elif case == "camera_id":
        hardware.camera.id = "/fixture/identical-sensor-other-port"
    elif case == "implicit_mode":
        camera.selected_still_mode = None
    elif case in ("unverified_clock", "unverified_gain", "unverified_focus"):
        report_path = path.parent / "run" / REPORT_NAME
        report = json.loads(report_path.read_bytes())
        if case == "unverified_clock":
            report["clock_check"] = {"state": "sync_unverified"}
        elif case == "unverified_gain":
            # Recheck measured values from the pinned still even when the report's flag says it passed.
            assert report["frames"][1]["analogue_gain_within_tolerance"] is True
            report["requested_analogue_gain"] *= 2
        else:
            report["requested_lens_position_dioptres"] = 0.0
        raw = manifest_bytes(report)
        report_path.write_bytes(raw)
        settings["first_light"]["report_sha256"] = sha256(raw).hexdigest()
    else:
        settings["capture_profile"] = {"exposure_us": light["exposure_us"] + 100, "analogue_gain": light["analogue_gain"],
                                       "exposure_tolerance_us": 1_000, "analogue_gain_tolerance": 0.02}
    path.write_bytes(manifest_bytes(settings))
    with pytest.raises(ValueError, match=message):
        create_configured_observatory(path, camera)
    assert hardware.capture_request.call_count == 2
    assert not (path.parent / "qualified-journal").exists()


def test_normal_launcher_attaches_the_api_to_its_camera(selected, home, monkeypatch):
    import main as launcher

    path, settings = selected
    camera = FixturePi()
    legacy = Flask(__name__)
    app = Mock(app=legacy)
    monkeypatch.setattr(launcher, "initialize_camera", lambda: camera)
    monkeypatch.setattr(launcher, "WandaApp", Mock(return_value=app))
    monkeypatch.setattr(launcher.signal, "signal", Mock())
    monkeypatch.setattr(launcher.config, "LOCAL_MODE", True)
    monkeypatch.setenv("WANDA_OBSERVATORY_CONFIG", str(path))
    launcher.main()

    app.run.assert_called_once_with()
    client = legacy.test_client()
    client.set_cookie("__Host-home", CAPTURE_COOKIE)
    data = {"node_id": NODE, "request_id": "from-launcher", "observed_revision": settings["revision"]}
    assert client.post(CAPTURE_PATH, json=data, headers={"Origin": ORIGIN}).status_code == 201
    assert camera.requests == 1


def test_home_lookup_uses_fixed_https_identity_path_and_rejects_redirects(monkeypatch):
    transport = Mock()
    result = {"contract": "dm.home-session/v1"}
    response = transport.return_value.getresponse.return_value
    response.status = 200
    response.read.return_value = json.dumps(result).encode()
    monkeypatch.setattr(observation_home.http.client, "HTTPSConnection", transport)
    assert observation_home.lookup_identity(ORIGIN, READER_COOKIE) == result
    transport.assert_called_once_with("wanda-home.example", None, timeout=3)
    transport.return_value.request.assert_called_once_with(
        "GET", "/access/identity", headers={"Accept": "application/json", "Cookie": f"__Host-home={READER_COOKIE}"},
    )
    response.status = 302
    with pytest.raises(OSError, match="Home identity unavailable"):
        observation_home.lookup_identity(ORIGIN, READER_COOKIE)
    assert transport.return_value.close.call_count == 2
