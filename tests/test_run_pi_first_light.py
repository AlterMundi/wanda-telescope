from hashlib import sha256
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from dev_tools import run_pi_first_light as first_light
from tests.test_pi_still_evidence import stub_pi_camera
from utils.observation import manifest_bytes


SOURCE = {
    "kind": "physical", "sensor": "stub-sensor", "lens": "fixture-lens", "clock_source": "fixture-clock",
    "field_of_view": {"horizontal_deg": 173, "vertical_deg": 177, "method": "fixture angular survey"},
}
NODE = "wanda-first-light-fixture"
SHUTTER = 80_000
GAIN = 1.25
EPOCH_NS = 1_765_000_000_000_000_000


@pytest.fixture
def pi(monkeypatch):
    backend = stub_pi_camera(
        monkeypatch, clock=SimpleNamespace(sleep=lambda _: None, monotonic_ns=lambda: 1_000, time_ns=lambda: EPOCH_NS),
    )
    driver = sys.modules["picamera2"].Picamera2
    driver.global_camera_info.return_value = [{"Model": SOURCE["sensor"], "Id": "/fixture/csi-0"}]
    hardware = driver.return_value
    hardware.camera.id = "/fixture/csi-0"
    hardware.camera_properties = {"Model": SOURCE["sensor"]}
    hardware.create_still_configuration.return_value = {
        "main": {"size": (24, 12), "format": "RGB888"}, "controls": {"FrameDurationLimits": (100, 30_000_000)},
    }
    hardware.camera_controls = {
        "AeEnable": (False, True, True), "ExposureTime": (100, 25_000_000, SHUTTER),
        "AnalogueGain": (1.0, 8.0, 1.0),
    }

    def still(level, exposure):
        request = Mock()
        request.make_array.return_value = np.full((12, 24, 3), level * 15, dtype=np.uint8)
        request.get_metadata.return_value = {
            "ExposureTime": exposure, "AnalogueGain": GAIN, "FrameWallClock": EPOCH_NS + level * 100_000_000,
        }
        return request

    hardware.capture_request.side_effect = [still(1, SHUTTER), still(2, SHUTTER - 100)]
    return backend, hardware


def run(tmp_path, pi, **overrides):
    backend, _ = pi
    output = tmp_path / "run"
    options = {
        "source": SOURCE, "node_id": NODE, "session_id": "first-light", "exposure_us": SHUTTER, "gain": GAIN,
        "camera_factory": lambda directory: backend(capture_dir=str(directory)), **overrides,
    }
    report = first_light.run_first_light(output, **options)
    assert report == json.loads((output / first_light.REPORT_NAME).read_bytes())
    return output, report


def test_two_stills_use_the_real_session_camera_pipeline_and_export_exact_bytes(tmp_path, pi):
    output, report = run(tmp_path, pi)

    assert report["session_verified"] and report["tracking_enabled"] is False
    assert report["opened_sensor_model"] == SOURCE["sensor"]
    assert report["opened_camera_id"] == "/fixture/csi-0"
    assert report["session"] == {"status": "completed", "images_captured": 2, "total_images": 2}
    assert report["field_of_view"] == SOURCE["field_of_view"]
    assert len({frame["capture_id"] for frame in report["frames"]}) == 2
    for number, frame in enumerate(report["frames"], 1):
        archive = output / frame["bundle"]
        manifest = (archive / "latest.json").read_bytes()
        assert sha256(manifest).hexdigest() == frame["manifest_sha256"]
        assert json.loads(manifest)["node_id"] == NODE
        assert frame["exposure_within_tolerance"] and frame["analogue_gain"] == GAIN
        assert frame["started_at_utc"] < frame["completed_at_utc"]
        assert (archive / frame["image"]["path"]).read_bytes() == (output / f"first-light/image_{number:04d}.jpg").read_bytes()
    _, hardware = pi
    assert hardware.capture_request.call_count == 2
    hardware.close.assert_called_once_with()


def test_mismatched_sensor_closes_hardware_without_capturing(tmp_path, pi):
    _, hardware = pi
    hardware.camera_properties = {"Model": "another-sensor"}
    _, report = run(tmp_path, pi)

    assert not report["session_verified"] and not report["frames"]
    assert report["opened_sensor_model"] == "another-sensor"
    assert "The opened sensor does not match the selected sensor" in report["issues"]
    hardware.capture_request.assert_not_called()
    hardware.close.assert_called_once_with()


def test_failed_second_still_keeps_first_without_counting_failed_capture(tmp_path, pi):
    backend, hardware = pi
    camera = backend(capture_dir=str(tmp_path / "run"))
    capture = camera.capture_file

    def capture_once(name):
        return False if name.endswith("image_0002.jpg") else capture(name)

    camera.capture_file = capture_once
    _, report = run(tmp_path, pi, camera_factory=lambda _: camera)
    assert not report["session_verified"]
    assert report["session"] == {"status": "error", "images_captured": 1, "total_images": 2}
    assert len(report["frames"]) == 1
    assert "Camera did not save the requested session still" in report["issues"]
    assert hardware.capture_request.call_count == 1


def test_missing_readback_or_large_exposure_clamp_keeps_actual_observations(tmp_path, pi):
    _, hardware = pi
    requests = list(hardware.capture_request.side_effect)
    requests[0].get_metadata.return_value.pop("AnalogueGain")
    requests[1].get_metadata.return_value["ExposureTime"] = SHUTTER // 2
    hardware.capture_request.side_effect = requests
    _, report = run(tmp_path, pi)

    assert not report["session_verified"] and len(report["frames"]) == 2
    assert report["frames"][0]["analogue_gain"] is None
    assert report["frames"][1]["exposure_us"] == SHUTTER // 2
    assert report["frames"][1]["exposure_within_tolerance"] is False


def test_cli_refuses_to_overwrite_existing_run(tmp_path, monkeypatch):
    source = tmp_path / "source.json"
    source.write_bytes(manifest_bytes(SOURCE))
    monkeypatch.setattr(sys, "argv", ["run", str(tmp_path), "--source-info", str(source), "--node-id", NODE,
                                     "--exposure-us", str(SHUTTER), "--gain", str(GAIN)])
    with pytest.raises(SystemExit) as exit_status:
        first_light.main()
    assert exit_status.value.code == 1
    assert not (tmp_path / first_light.REPORT_NAME).exists()
