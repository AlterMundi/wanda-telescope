from datetime import datetime, timezone
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, call

import cv2
import numpy as np
import pytest

from camera.pi_still import PiStillBusy, STILL_PRIVATE_PREFIX, save_still_evidence
from session.controller import SessionController


def stub_pi_camera(monkeypatch):
    modules = {
        "libcamera": {"controls": SimpleNamespace(AwbModeEnum=SimpleNamespace(Auto=0))},
        "picamera2": {"Picamera2": Mock()},
        "picamera2.encoders": {"H264Encoder": Mock()},
        "picamera2.outputs": {"FileOutput": Mock()},
    }
    for name, attributes in modules.items():
        module = ModuleType(name)
        vars(module).update(attributes)
        monkeypatch.setitem(sys.modules, name, module)
    source = Path(__file__).resolve().parents[1] / "camera/implementations/pi_camera.py"
    spec = importlib.util.spec_from_file_location("camera.implementations._pi_evidence_test", source)
    backend = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(backend)
    monkeypatch.setattr(backend, "time", SimpleNamespace(sleep=lambda _: None))
    return backend.PiCamera


def test_pi_session_records_request_controls_and_keeps_jpeg_identity(tmp_path, monkeypatch):
    camera = stub_pi_camera(monkeypatch)(capture_dir=str(tmp_path))
    camera.started = True
    camera.update_camera_settings = Mock()
    failed, first, second = Mock(), Mock(), Mock()
    failed.get_metadata.side_effect = RuntimeError("request lost")
    first.make_array.return_value = np.full((8, 10, 3), 17, dtype=np.uint8)
    first.get_metadata.return_value = {
        "ExposureTime": 80_000, "AnalogueGain": 1.25,
        "FrameDuration": 85_000, "SensorTimestamp": 900_000_000,
        "FrameWallClock": 1795894096000000000,
    }
    second.make_array.return_value = np.full((8, 10, 3), 81, dtype=np.uint8)
    second.get_metadata.return_value = {}
    camera.camera = Mock()
    camera.camera.create_preview_configuration.return_value = {}
    camera.camera.capture_request.side_effect = [failed, first, second]

    session = SessionController(camera, Mock(), str(tmp_path))
    assert session.start_session("evidence-session", total_images=2, enable_tracking=False)
    session.session_thread.join(timeout=5)
    assert not session.session_thread.is_alive()
    assert session.get_session_status()["status"] == "completed"
    assert camera.started
    assert camera.camera.capture_request.call_args_list == [call(flush=True)] * 3
    for request in (failed, first, second):
        request.make_array.assert_called_once_with("main")
        request.release.assert_called_once()

    records = []
    for index, shade in enumerate((17, 81), start=1):
        jpeg = tmp_path / "evidence-session" / f"image_{index:04d}.jpg"
        metadata = jpeg.with_name(f"{STILL_PRIVATE_PREFIX}{jpeg.name}.json")
        record = json.loads(metadata.read_text())
        assert record["schema"] == "wanda.pi-still-evidence/v1"
        assert record["image"] == {
            "name": jpeg.name, "width_px": 10, "height_px": 8,
            "byte_count": jpeg.stat().st_size, "sha256": sha256(jpeg.read_bytes()).hexdigest(),
        }
        assert cv2.imread(str(jpeg))[0, 0].tolist() == [shade] * 3
        assert datetime.fromisoformat(record["frame_received_at_utc"]).tzinfo == timezone.utc
        records.append(record)

    measured, unknown = records
    assert measured["requested"]["exposure_us"] == 100_000
    assert measured["exposure_us"] == 80_000 and measured["analogue_gain"] == 1.25
    assert measured["frame_duration_us"] == 85_000
    assert measured["sensor_timestamp_ns"] == 900_000_000
    assert measured["frame_wall_clock_ns"] == 1795894096000000000
    assert all(unknown[key] is None for key in ("exposure_us", "analogue_gain", "frame_wall_clock_ns"))


def test_interrupted_replacement_leaves_no_stale_sidecar(tmp_path, monkeypatch):
    import os

    jpeg = tmp_path / "capture.jpg"
    expected = jpeg.with_name(f"{STILL_PRIVATE_PREFIX}{jpeg.name}.json")
    frame = np.zeros((8, 8, 3), dtype=np.uint8)
    save_still_evidence(jpeg, frame, {"ExposureTime": 90_000}, "2025-10-01T00:00:00+00:00", {})
    assert expected.exists()
    replace = os.replace

    def fail_record(source, destination):
        if destination == expected:
            raise OSError("evidence commit interrupted")
        replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_record)
    with pytest.raises(OSError, match="evidence commit interrupted"):
        save_still_evidence(jpeg, frame, {"ExposureTime": 60_000}, "2025-10-01T00:00:01+00:00", {})
    assert jpeg.exists()
    assert not expected.exists()
    assert list(tmp_path.iterdir()) == [jpeg]


def test_remote_pi_still_does_not_retry_a_failed_sensor_request(tmp_path, monkeypatch):
    camera = stub_pi_camera(monkeypatch)(capture_dir=str(tmp_path))
    camera.camera = Mock()
    camera.update_camera_settings = Mock()
    request = camera.camera.capture_request.return_value
    request.make_array.side_effect = RuntimeError("sensor request lost")
    with pytest.raises(RuntimeError, match="sensor request lost"):
        camera.capture_file_once(str(tmp_path / "remote.jpg"))
    camera.camera.capture_request.assert_called_once_with(flush=True)
    request.release.assert_called_once()
    camera.is_recording = True
    with pytest.raises(PiStillBusy, match="video recording"):
        camera.capture_file_once(str(tmp_path / "remote.jpg"))
    camera.camera.capture_request.assert_called_once_with(flush=True)
