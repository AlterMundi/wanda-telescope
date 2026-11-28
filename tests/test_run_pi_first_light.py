from hashlib import sha256
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock, call

import numpy as np
import pytest

from camera.pi_still import PiStillModeMismatch
from dev_tools import run_pi_first_light as first_light
from tests.test_pi_still_evidence import simulated_dng, stub_pi_camera
from utils.observation import manifest_bytes


SOURCE = {
    "kind": "physical", "sensor": "stub-sensor", "lens": "fixture-lens", "clock_source": "fixture-clock",
    "field_of_view": {"horizontal_deg": 173, "vertical_deg": 177, "method": "fixture angular survey"},
}
NODE = "wanda-first-light-fixture"
SHUTTER = 80_000
GAIN = 1.25
EPOCH_NS = 1_765_000_000_000_000_000
MODE = (24, 12, 12)


@pytest.fixture
def pi(monkeypatch):
    backend = stub_pi_camera(
        monkeypatch, clock=SimpleNamespace(sleep=lambda _: None, monotonic_ns=lambda: 1_000, time_ns=lambda: EPOCH_NS),
    )
    driver = sys.modules["picamera2"].Picamera2
    driver.global_camera_info.return_value = [{"Model": SOURCE["sensor"], "Id": "/fixture/csi-0"}]
    hardware = driver.return_value
    hardware.camera.id = "/fixture/csi-0"
    hardware.sensor_modes = [{"size": MODE[:2], "bit_depth": MODE[2], "fps": 30, "crop_limits": (0, 0, 96, 48)}]
    configuration = {
        "sensor": {"output_size": MODE[:2], "bit_depth": MODE[2]},
        "transform": SimpleNamespace(hflip=False, vflip=False, transpose=False),
    }
    hardware.camera_configuration.return_value = configuration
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
        request.config = configuration
        request.make_array.return_value = np.full((12, 24, 3), level * 15, dtype=np.uint8)
        request.get_metadata.return_value = {
            "ExposureTime": exposure, "AnalogueGain": GAIN, "FrameWallClock": EPOCH_NS + level * 100_000_000,
            "ScalerCrop": (0, 0, 96, 48),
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


def test_first_light_applies_and_reports_the_same_pinned_mode_in_both_stills(tmp_path, pi):
    backend, hardware = pi
    _, report = run(tmp_path, pi, camera_factory=lambda directory: backend(str(directory), still_mode=MODE))

    assert report["session_verified"] and report["selected_still_mode"] == list(MODE)
    assert all(frame["pi_imaging"]["sensor_output_size_px"] == list(MODE[:2])
               and frame["pi_imaging"]["sensor_bit_depth"] == MODE[2] for frame in report["frames"])
    still = {"main": {"size": MODE[:2], "format": "RGB888"}, "sensor": {"output_size": MODE[:2], "bit_depth": MODE[2]}}
    assert hardware.create_still_configuration.call_args_list == [call(**still, buffer_count=2), call(**still), call(**still)]


def test_pinned_mode_keeps_raw_and_jpeg_from_the_same_completed_request(tmp_path, pi):
    backend, hardware = pi
    camera = backend(str(tmp_path), still_mode=MODE)
    camera.initialize()
    requests = list(hardware.capture_request.side_effect)
    requests[0].save_dng.side_effect = lambda destination: Path(destination).write_bytes(simulated_dng())
    hardware.capture_request.side_effect = requests
    camera.save_raw = True
    output = tmp_path / "optical.jpg"
    assert camera.capture_file_once(output)
    settings = hardware.create_still_configuration.call_args.kwargs
    assert settings["sensor"] == {"output_size": MODE[:2], "bit_depth": MODE[2]}
    assert settings["raw"] == {}
    evidence = json.loads((tmp_path / ".wanda-frame-optical.jpg.json").read_bytes())
    assert evidence["pi_imaging"]["sensor_bit_depth"] == MODE[2]
    assert evidence["raw"]["sha256"] == sha256(simulated_dng()).hexdigest()


def test_changed_completed_mode_never_writes_or_retries_the_still(tmp_path, pi):
    backend, hardware = pi
    camera = backend(str(tmp_path), still_mode=MODE)
    camera.initialize()
    requests = list(hardware.capture_request.side_effect)
    requests[0].config = {"sensor": {"output_size": MODE[:2], "bit_depth": 8}}
    hardware.capture_request.side_effect = requests
    output = tmp_path / "different-mode.jpg"
    with pytest.raises(PiStillModeMismatch, match="completed still mode"):
        camera.capture_file(output)
    assert not output.exists()
    hardware.capture_request.assert_called_once()
    requests[0].release.assert_called_once()
