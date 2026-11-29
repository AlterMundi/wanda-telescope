from datetime import datetime, timezone
from hashlib import sha256
import importlib.util
from io import BytesIO
import json
from pathlib import Path
from stat import S_IMODE
import sys
import time
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, call

import cv2
import numpy as np
from PIL import Image, TiffImagePlugin
import pytest

from camera.pi_still import PiStillBusy, STILL_PRIVATE_PREFIX, save_still_evidence
from dev_tools.export_pi_observation import export_pi_observation
from dev_tools.measure_mount_astrometry import exposure_midpoint
from session.controller import SessionController


def stub_pi_camera(monkeypatch, *, clock=None):
    modules = {
        "libcamera": {"controls": SimpleNamespace(AwbModeEnum=SimpleNamespace(Auto=0), AfModeEnum=SimpleNamespace(Manual=0))},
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
    monkeypatch.setattr(backend, "time", clock or SimpleNamespace(
        sleep=lambda _: None, monotonic_ns=time.monotonic_ns, time_ns=time.time_ns,
    ))
    return backend.PiCamera


def simulated_dng():
    buffer = BytesIO()
    tags = TiffImagePlugin.ImageFileDirectory_v2()
    tags[50706] = bytes([1, 4, 0, 0])
    Image.fromarray(np.full((12, 16), 820, dtype=np.uint16)).save(buffer, format="TIFF", tiffinfo=tags)
    return buffer.getvalue()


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


@pytest.mark.parametrize("include_raw", [False, True])
def test_interrupted_replacement_leaves_no_stale_sidecar(tmp_path, monkeypatch, include_raw):
    import os

    jpeg = tmp_path / "capture.jpg"
    expected = jpeg.with_name(f"{STILL_PRIVATE_PREFIX}{jpeg.name}.json")
    frame = np.zeros((8, 8, 3), dtype=np.uint8)
    save_still_evidence(jpeg, frame, {"ExposureTime": 90_000}, "2025-10-01T00:00:00+00:00", {})
    assert expected.exists()
    raw_dng = tmp_path / "staged.dng" if include_raw else None
    if raw_dng is not None:
        raw_dng.write_bytes(simulated_dng())
    replace = os.replace

    def fail_record(source, destination):
        if destination == expected:
            raise OSError("evidence commit interrupted")
        replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_record)
    with pytest.raises(OSError, match="evidence commit interrupted"):
        save_still_evidence(jpeg, frame, {"ExposureTime": 60_000}, "2025-10-01T00:00:01+00:00", {}, raw_dng=raw_dng)
    assert jpeg.exists()
    assert not expected.exists()
    assert list(tmp_path.iterdir()) == [jpeg]


def test_opted_in_raw_binds_the_dng_and_jpeg_from_one_request(tmp_path, monkeypatch):
    camera = stub_pi_camera(monkeypatch)(capture_dir=str(tmp_path))
    camera.camera = Mock()
    camera.update_camera_settings = Mock()
    camera.save_raw = True
    request = camera.camera.capture_request.return_value
    request.make_array.return_value = np.full((8, 10, 3), 17, dtype=np.uint8)
    request.get_metadata.return_value = {"ExposureTime": 80_000, "AnalogueGain": 1.25}
    raw_contents = simulated_dng()

    def save_dng(filename):
        request.release.assert_not_called()
        Path(filename).write_bytes(raw_contents)

    request.save_dng.side_effect = save_dng
    jpeg = tmp_path / "capture.jpg"
    assert camera.capture_file_once(str(jpeg)) is True
    camera.camera.create_still_configuration.assert_called_once_with(main={"format": "RGB888"}, raw={})
    camera.camera.capture_request.assert_called_once_with(flush=True)
    assert request.method_calls == [call.make_array("main"), call.get_metadata(), call.save_dng(request.save_dng.call_args.args[0]), call.release()]

    record_path = tmp_path / ".wanda-frame-capture.jpg.json"
    dng_path = tmp_path / ".wanda-frame-capture.jpg.dng"
    record = json.loads(record_path.read_bytes())
    assert record["exposure_us"] == 80_000 and record["analogue_gain"] == 1.25
    assert record["image"]["sha256"] == sha256(jpeg.read_bytes()).hexdigest()
    assert dng_path.read_bytes() == raw_contents
    assert S_IMODE(dng_path.stat().st_mode) == 0o600
    assert record["raw"] == {
        "format": "dng", "name": dng_path.name,
        "byte_count": len(raw_contents), "sha256": sha256(raw_contents).hexdigest(),
    }

    camera.save_raw = False
    request.save_dng.reset_mock()
    assert camera.capture_file_once(str(jpeg)) is True
    request.save_dng.assert_not_called()
    assert "raw" not in json.loads(record_path.read_bytes())
    assert set(tmp_path.iterdir()) == {jpeg, record_path}


def test_raw_encoder_failure_releases_the_request_and_cleans_staging(tmp_path, monkeypatch):
    camera = stub_pi_camera(monkeypatch)(capture_dir=str(tmp_path))
    camera.camera = Mock()
    camera.update_camera_settings = Mock()
    camera.save_raw = True
    camera.started = True
    request = camera.camera.capture_request.return_value
    request.make_array.return_value = np.zeros((8, 10, 3), dtype=np.uint8)
    request.get_metadata.return_value = {}

    def fail_dng(filename):
        Path(filename).write_bytes(b"partial data")
        raise OSError("DNG write failed")

    request.save_dng.side_effect = fail_dng
    with pytest.raises(OSError, match="DNG write failed"):
        camera.capture_file_once(str(tmp_path / "failed.jpg"))
    request.release.assert_called_once()
    camera.camera.capture_request.assert_called_once_with(flush=True)
    assert camera.started
    assert not list(tmp_path.iterdir())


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


def test_preview_ceiling_does_not_replace_the_next_still_request(tmp_path, monkeypatch):
    camera = stub_pi_camera(monkeypatch)(capture_dir=str(tmp_path))
    picamera = sys.modules["picamera2"].Picamera2
    picamera.global_camera_info.return_value = [{"Model": "imx219", "Id": "test-connector"}]
    hardware = picamera.return_value
    hardware.camera_properties = {"Model": "imx219"}

    still = {"main": {"size": (3280, 2464), "format": "RGB888"}, "controls": {"FrameDurationLimits": (100, 80_000_000)}}
    preview = {"main": {"size": (1440, 1080), "format": "RGB888"}, "controls": {"FrameDurationLimits": (100, 83_333)}}
    hardware.create_still_configuration.return_value = still
    hardware.create_preview_configuration.return_value = preview

    def configure(config):
        hardware.camera_controls = {
            "AeEnable": (False, True, True),
            "ExposureTime": (50, 1_000_000 if config is preview else 50_000_000, 10_000),
            "AnalogueGain": (1.0, 2.0 if config is preview else 4.0, 1.0),
        }

    hardware.configure.side_effect = configure
    camera.initialize()
    assert camera.sensor_model == "imx219"
    picamera.assert_called_once_with()
    picamera.load_tuning_file.assert_not_called()
    camera.configure(camera.create_preview_configuration())
    camera.started = True

    camera.set_exposure_us(60_000_000, gain=8.0)
    preview_controls = {"AeEnable": False, "ExposureTime": 83_333, "AnalogueGain": 2.0}
    hardware.set_controls.assert_called_with(preview_controls)
    assert camera.get_exposure_us() == 60_000_000

    request = Mock()
    request.make_array.return_value = np.zeros((8, 10, 3), dtype=np.uint8)
    request.get_metadata.return_value = {
        "ExposureTime": 49_998_000, "AnalogueGain": 4.0,
        "LensPosition": 0.0,
        "ScalerCrop": SimpleNamespace(x=15, y=24, width=3190, height=2330),
    }
    request.config = {
        "sensor": {"output_size": (3280, 2464), "bit_depth": 10},
        "transform": SimpleNamespace(hflip=False, vflip=False, transpose=False),
    }
    hardware.capture_request.return_value = request
    hardware.reset_mock()
    jpeg = tmp_path / "still.jpg"
    assert camera.capture_file_once(jpeg)
    hardware.create_still_configuration.assert_called_once_with(main={"format": "RGB888"})
    hardware.assert_has_calls([
        call.configure(still),
        call.set_controls({"AeEnable": False, "ExposureTime": 50_000_000, "AnalogueGain": 4.0}),
        call.start(),
    ])
    hardware.set_controls.assert_called_with(preview_controls)
    assert camera.get_exposure_us() == 60_000_000
    assert camera.gain == 8.0
    evidence = json.loads((tmp_path / ".wanda-frame-still.jpg.json").read_bytes())
    assert evidence["requested"] == {"exposure_mode": "manual", "exposure_us": 60_000_000, "analogue_gain": 8.0}
    assert evidence["exposure_us"] == 49_998_000 and evidence["analogue_gain"] == 4.0
    assert evidence["lens_position_dioptres"] == 0.0
    assert evidence["pi_imaging"] == {
        "sensor_model": "imx219", "sensor_output_size_px": [3280, 2464], "sensor_bit_depth": 10,
        "scaler_crop_px": [15, 24, 3190, 2330], "transform": {"hflip": False, "vflip": False, "transpose": False},
    }


@pytest.mark.parametrize("scientific_profile", [{"version": 2}, None])
def test_only_a_recognized_imx477_requests_the_scientific_tuning(tmp_path, monkeypatch, scientific_profile):
    camera = stub_pi_camera(monkeypatch)(capture_dir=str(tmp_path))
    picamera = sys.modules["picamera2"].Picamera2
    picamera.global_camera_info.return_value = [{"Model": "IMX477", "Id": "test-connector"}]
    picamera.return_value.camera_controls = {}
    picamera.return_value.create_still_configuration.return_value = {}
    if scientific_profile is None:
        picamera.load_tuning_file.side_effect = RuntimeError("Tuning file not found")
    else:
        picamera.load_tuning_file.return_value = scientific_profile
    camera.initialize()
    picamera.load_tuning_file.assert_called_once_with("imx477_scientific.json")
    picamera.assert_called_once_with(**({"tuning": scientific_profile} if scientific_profile else {}))


def test_still_refuses_capture_if_the_driver_rejects_its_controls(tmp_path, monkeypatch):
    camera = stub_pi_camera(monkeypatch)(capture_dir=str(tmp_path))
    camera.camera = Mock()
    camera.camera.create_still_configuration.return_value = {}
    camera.camera.camera_controls = {"ExposureTime": (100, 60_000_000, 10_000)}
    camera.camera.set_controls.side_effect = RuntimeError("Shutter control refused")
    with pytest.raises(RuntimeError, match="Shutter control refused"):
        camera.capture_file_once(tmp_path / "failed.jpg")
    camera.camera.start.assert_not_called()
    camera.camera.capture_request.assert_not_called()
    assert not list(tmp_path.iterdir())


def test_long_still_uses_the_first_post_switch_exposure(tmp_path, monkeypatch):
    epoch_ns = 1_735_689_600_000_000_000
    trigger = 1_000_000_000
    exposure_us = 60_000_000
    now = trigger

    def clock_now():
        return now

    def sleep(seconds):
        nonlocal now
        now += int(seconds * 1_000_000_000)

    clock = SimpleNamespace(sleep=Mock(side_effect=sleep), monotonic_ns=clock_now, time_ns=lambda: epoch_ns + now - trigger)
    import camera.pi_still as evidence_module
    monkeypatch.setattr(evidence_module, "datetime", SimpleNamespace(
        now=lambda tz: datetime.fromtimestamp(clock.time_ns() / 1_000_000_000, tz=tz),
    ))
    camera = stub_pi_camera(monkeypatch, clock=clock)(capture_dir=str(tmp_path))
    hardware = camera.camera = Mock()
    hardware.camera_controls = {"ExposureTime": (100, 120_000_000, 10_000)}
    hardware.create_still_configuration.return_value = {}
    camera.exposure_us = exposure_us

    def start():
        # The camera starts exposing while the start call is still returning.
        sleep(0.1)

    hardware.start.side_effect = start
    request = Mock()
    request.make_array.return_value = np.zeros((8, 10, 3), dtype=np.uint8)

    def get_next_request(*, flush):
        threshold = now if flush is True else flush
        # Apply Picamera2's exposure-start rule to an old frame and two new ones.
        chosen_start = next(stamp for stamp in (trigger - 1, trigger + 20_000_000, trigger + 60_040_000_000) if stamp >= threshold)
        readout = chosen_start + exposure_us * 1_000
        request.get_metadata.return_value = {
            "ExposureTime": exposure_us, "AnalogueGain": 1.0, "SensorTimestamp": readout,
            "FrameWallClock": epoch_ns + readout - trigger,
        }
        sleep((readout + 30_000_000 - now) / 1_000_000_000)
        return request

    hardware.capture_request.side_effect = get_next_request
    jpeg = tmp_path / "long.jpg"
    assert camera.capture_file_once(jpeg)
    hardware.capture_request.assert_called_once_with(flush=trigger)
    clock.sleep.assert_not_called()
    request.release.assert_called_once()
    assert now - trigger == 60_050_000_000
    observation = export_pi_observation(
        jpeg, tmp_path / "long-bundle", node_id="wanda-simulated",
        source={"kind": "simulated", "fixture_id": "long-pi-exposure"},
    )
    assert observation["started_at_utc"] == "2025-01-01T00:00:00.020000Z"
    assert observation["completed_at_utc"] == "2025-01-01T00:01:00.050000Z"
    assert exposure_midpoint(observation).isoformat() == "2025-01-01T00:00:30.020000+00:00"
