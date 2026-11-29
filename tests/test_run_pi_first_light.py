from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
from shutil import copytree
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock, call

import numpy as np
import pytest

from camera.pi_still import PiStillModeMismatch
from dev_tools import run_pi_first_light as first_light
from dev_tools.export_pi_observation import publish_pi_observation
from dev_tools.record_pi_dark import select_light
from tests.test_pi_still_evidence import simulated_dng, stub_pi_camera
from utils.observation import manifest_bytes
from utils.observation_files import load_archive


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
        assert frame["exposure_within_tolerance"] and frame["analogue_gain_within_tolerance"]
        assert frame["analogue_gain"] == GAIN
        assert frame["started_at_utc"] < frame["completed_at_utc"]
        assert (archive / frame["image"]["path"]).read_bytes() == (output / f"first-light/image_{number:04d}.jpg").read_bytes()
    _, hardware = pi
    assert hardware.capture_request.call_count == 2
    hardware.close.assert_called_once_with()


def clock_sample(realtime_ns, boottime_ns, synchronized=True):
    return {"boottime_before_ns": boottime_ns, "realtime_ns": realtime_ns,
            "boottime_after_ns": boottime_ns + 100, "ntp_synchronized": synchronized}


@pytest.mark.parametrize(("case", "expected"), [
    ("steady", "verified"), ("stepped", "offset_change_exceeds_bound"), ("no_sync", "sync_unverified"),
    ("no_bracket", "missing_bracket"), ("outside", "frame_times_unverified"), ("missing_start", "frame_times_unverified"),
])
def test_first_light_brackets_frame_utc_and_keeps_stills_on_clock_failure(tmp_path, pi, monkeypatch, case, expected):
    class ReceiptClock(datetime):
        @classmethod
        def now(cls, tz):
            epoch = datetime.fromtimestamp(EPOCH_NS // 1_000_000_000, timezone.utc)
            return (epoch + timedelta(milliseconds=300)).astimezone(tz)

    monkeypatch.setattr("camera.pi_still.datetime", ReceiptClock)
    initial_ns = EPOCH_NS - 1_000
    elapsed_ns = 250_000_000 if case == "outside" else 400_000_000
    change_ns = 5_000_000 if case == "stepped" else 0
    begin = clock_sample(initial_ns, 100_000)
    end = clock_sample(initial_ns + elapsed_ns + change_ns, 100_000 + elapsed_ns, synchronized=case != "no_sync")
    sample = Mock(side_effect=[begin, None if case == "no_bracket" else end])
    monkeypatch.setattr(first_light, "sample_clock", sample)
    if case == "missing_start":
        _, hardware = pi
        frames = list(hardware.capture_request.side_effect)
        frames[0].get_metadata.return_value.pop("FrameWallClock")
        hardware.capture_request.side_effect = frames

    directory, report = run(tmp_path, pi, max_clock_shift_ms=1)
    check = report["clock_check"]
    assert check["state"] == expected and report["session_verified"] is (case == "steady")
    assert len(report["frames"]) == 2 and report["session"]["images_captured"] == 2
    assert sample.call_args_list == [call(before_capture=True), call(before_capture=False)]
    if case != "no_bracket":
        assert check["offset_change_ns"] == {"minimum": change_ns - 100, "maximum": change_ns + 100}
    assert json.loads((directory / first_light.ADMISSION).read_bytes())["report"]["clock_check"]["after"] is None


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
    assert report["frames"][0]["analogue_gain_within_tolerance"] is None
    assert report["frames"][1]["exposure_us"] == SHUTTER // 2
    assert report["frames"][1]["exposure_within_tolerance"] is False


@pytest.mark.parametrize(("measured", "tolerance", "verified"), [
    (1.245, None, True), (1.0, None, False), (1.125, 0.125, True), (1.245, 0, False),
])
def test_first_light_checks_measured_gain_and_keeps_a_mismatched_still(tmp_path, pi, measured, tolerance, verified):
    _, hardware = pi
    requests = list(hardware.capture_request.side_effect)
    requests[1].get_metadata.return_value["AnalogueGain"] = measured
    hardware.capture_request.side_effect = requests

    directory, report = run(tmp_path, pi, gain_tolerance=tolerance)

    assert report["session_verified"] is verified
    assert report["analogue_gain_tolerance"] == (GAIN * 0.01 if tolerance is None else tolerance)
    assert len(report["frames"]) == 2 and report["frames"][0]["analogue_gain_within_tolerance"] is True
    frame = report["frames"][1]
    assert frame["analogue_gain"] == measured and frame["analogue_gain_within_tolerance"] is verified
    assert frame["exposure_within_tolerance"] is True
    assert bool(report["issues"]) is not verified
    inspected = select_light(directory, frame["capture_id"])
    assert inspected["first_light_gain_within_tolerance"] is verified


def test_cli_refuses_to_overwrite_existing_run(tmp_path, monkeypatch):
    source = tmp_path / "source.json"
    source.write_bytes(manifest_bytes(SOURCE))
    monkeypatch.setattr(sys, "argv", ["run", str(tmp_path), "--source-info", str(source), "--node-id", NODE,
                                     "--exposure-us", str(SHUTTER), "--gain", str(GAIN)])
    with pytest.raises(SystemExit) as exit_status:
        first_light.main()
    assert exit_status.value.code == 1
    assert not (tmp_path / first_light.REPORT_NAME).exists()


@pytest.mark.parametrize(("requested", "applied", "second_readback"), [
    (0.0, 0.0, 0.0), (0.0, 0.0, 0.25), (0.0, 0.0, None),
    (0.1, 0.10000000149011612, 0.10000000149011612),
])
def test_first_light_locks_supported_focus_across_both_stills(tmp_path, pi, requested, applied, second_readback):
    _, hardware = pi
    hardware.camera_controls.update(AfMode=(0, 2, 0), LensPosition=(0.0, 8.0, 1.0))
    requests = list(hardware.capture_request.side_effect)
    requests[0].get_metadata.return_value["LensPosition"] = applied
    requests[1].get_metadata.return_value["LensPosition"] = second_readback
    hardware.capture_request.side_effect = requests

    output, report = run(tmp_path, pi, focus_dioptres=requested)

    verified = second_readback == applied
    assert report["requested_lens_position_dioptres"] == applied
    assert report["session_verified"] is verified
    assert [frame["fixed_focus_verified"] for frame in report["frames"]] == [True, verified]
    assert select_light(output, report["frames"][1]["capture_id"])["first_light_focus_verified"] is verified
    pending_focus = False
    for event in hardware.method_calls:
        if event[0] == "configure":
            pending_focus = False
        elif event == call.set_controls({"AfMode": 0, "LensPosition": applied}):
            pending_focus = True
        elif event == call.start():
            assert pending_focus
    assert hardware.start.call_count == hardware.capture_request.call_count == 2
    for index, measured in enumerate((applied, second_readback), 1):
        sidecar = output / "first-light" / f".wanda-frame-image_{index:04d}.jpg.json"
        evidence = json.loads(sidecar.read_bytes())
        assert evidence["requested_lens_position_dioptres"] == applied
        assert evidence.get("lens_position_dioptres") == measured


@pytest.mark.parametrize("controls", ({}, {"AfMode": (0, 2, 0), "LensPosition": (1.0, 8.0, 1.0)}))
def test_first_light_refuses_an_unsupported_focus_before_capturing(tmp_path, pi, controls):
    _, hardware = pi
    hardware.camera_controls.update(controls)
    output, report = run(tmp_path, pi, focus_dioptres=0.0)
    assert report["session_verified"] is False and not report["frames"]
    assert any("does not advertise manual focus" in issue for issue in report["issues"])
    assert not (output / first_light.ADMISSION).exists()
    hardware.start.assert_not_called()
    hardware.capture_request.assert_not_called()
    hardware.close.assert_called_once_with()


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


INTERRUPTED_RUN = """
import json
import os
from pathlib import Path
import sys

import pytest

from dev_tools import run_pi_first_light as first_light
from tests.test_run_pi_first_light import EPOCH_NS, GAIN, MODE, NODE, SHUTTER, SOURCE, clock_sample, pi

backend, hardware = pi.__wrapped__(pytest.MonkeyPatch())
frames = list(hardware.capture_request.side_effect)
focus = None
if sys.argv[3:] == ['fixed-focus']:
    focus = 0.0
    hardware.camera_controls.update(AfMode=(0, 2, 0), LensPosition=(0.0, 8.0, 1.0))
    frames[0].get_metadata.return_value['LensPosition'] = focus
frames = iter(frames)

def first_then_exit(**options):
    if hardware.capture_request.call_count == 2:
        os._exit(73)
    return next(frames)

hardware.capture_request.side_effect = first_then_exit
source = json.loads(Path(sys.argv[2]).read_bytes()) if len(sys.argv) > 2 else SOURCE
maximum = None
if sys.argv[3:] == ['check-clock']:
    maximum = 1
    first_light.sample_clock = lambda **_: clock_sample(EPOCH_NS - 1_000, 100_000)
first_light.run_first_light(Path(sys.argv[1]), source=source, node_id=NODE, session_id='first-light', exposure_us=SHUTTER,
                            gain=GAIN, max_clock_shift_ms=maximum, focus_dioptres=focus,
                            camera_factory=lambda directory: backend(str(directory), still_mode=MODE))
"""


def interrupt_capture(directory, *arguments):
    result = subprocess.run([sys.executable, "-c", INTERRUPTED_RUN, str(directory), *map(str, arguments)],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 73, result.stderr
    assert (directory / first_light.ADMISSION).is_file()
    assert not (directory / first_light.REPORT_NAME).exists()
    assert not (directory / "first-light/image_0002.jpg").exists()


@pytest.fixture
def interrupted(tmp_path):
    directory = tmp_path / "interrupted"
    interrupt_capture(directory)
    return directory


def test_recovers_the_observation_offline_after_the_capture_process_exits(interrupted, monkeypatch):
    open_camera = Mock(side_effect=AssertionError("Offline recovery must not import the driver or open a camera"))
    monkeypatch.setattr(first_light, "open_pi_camera", open_camera)
    monkeypatch.setattr(sys, "argv", ["run", str(interrupted), "--recover"])
    assert first_light.main() == 2
    report_path = interrupted / first_light.REPORT_NAME
    raw = report_path.read_bytes()
    report = json.loads(raw)
    assert report["recovered_from_interrupted_run"] and not report["session_verified"] and report["session"] is None
    assert report["run_finished_at_utc"] is None and report["recovered_at_utc"]
    assert report["opened_camera_id"] == "/fixture/csi-0" and report["selected_still_mode"] == list(MODE)
    assert report["admission_sha256"] == sha256((interrupted / first_light.ADMISSION).read_bytes()).hexdigest()
    frame, = report["frames"]
    assert frame["exposure_us"] == SHUTTER and frame["analogue_gain"] == GAIN
    manifest, observation, jpeg = load_archive(interrupted / frame["bundle"], NODE, frame["manifest_sha256"])
    assert observation["field_of_view"] == SOURCE["field_of_view"]
    assert observation["capture_id"] == frame["capture_id"] and sha256(manifest).hexdigest() == frame["manifest_sha256"]
    assert jpeg == (interrupted / "first-light/image_0001.jpg").read_bytes()
    selected = select_light(interrupted, frame["capture_id"], report_sha256=sha256(raw).hexdigest())
    assert selected["manifest_sha256"] == frame["manifest_sha256"] and not selected["session_verified"]
    assert first_light.recover_first_light(interrupted) == report and report_path.read_bytes() == raw
    open_camera.assert_not_called()


def test_recovers_earlier_admission_without_inventing_a_gain_check(interrupted):
    admission_path = interrupted / first_light.ADMISSION
    admission = json.loads(admission_path.read_bytes())
    del admission["report"]["analogue_gain_tolerance"]
    admission_path.write_bytes(manifest_bytes(admission))

    report = first_light.recover_first_light(interrupted)

    frame, = report["frames"]
    assert frame["analogue_gain"] == GAIN and frame["analogue_gain_within_tolerance"] is None
    assert "first_light_gain_within_tolerance" not in select_light(interrupted, frame["capture_id"])


def test_interrupted_fixed_focus_session_keeps_same_frame_verification(tmp_path):
    directory, source = tmp_path / "interrupted", tmp_path / "source.json"
    source.write_bytes(manifest_bytes(SOURCE))
    interrupt_capture(directory, source, "fixed-focus")

    report = first_light.recover_first_light(directory)

    frame, = report["frames"]
    assert report["requested_lens_position_dioptres"] == frame["lens_position_dioptres"] == 0.0
    assert frame["fixed_focus_verified"] and not report["session_verified"]


def test_interrupted_clock_check_cannot_be_completed_in_a_later_recovery(tmp_path, monkeypatch):
    directory, source = tmp_path / "interrupted", tmp_path / "source.json"
    source.write_bytes(manifest_bytes(SOURCE))
    interrupt_capture(directory, source, "check-clock")
    probe = Mock(side_effect=AssertionError("A late clock probe cannot bracket an interrupted exposure"))
    monkeypatch.setattr(first_light, "sample_clock", probe)
    recovered = first_light.recover_first_light(directory)
    assert len(recovered["frames"]) == 1 and not recovered["session_verified"]
    assert recovered["clock_check"]["state"] == "missing_bracket" and recovered["clock_check"]["after"] is None
    probe.assert_not_called()


@pytest.mark.parametrize("change", ["changed_jpeg", "wrong_sensor", "wrong_request", "missing_sidecar"])
def test_interrupted_recovery_requires_the_exact_saved_pair(interrupted, change):
    jpeg = interrupted / "first-light/image_0001.jpg"
    sidecar = jpeg.with_name(".wanda-frame-image_0001.jpg.json")
    if change == "changed_jpeg":
        jpeg.write_bytes(jpeg.read_bytes() + b"other")
    elif change == "missing_sidecar":
        sidecar.unlink()
    else:
        record = json.loads(sidecar.read_bytes())
        if change == "wrong_sensor":
            record["pi_imaging"]["sensor_model"] = "foreign sensor"
        else:
            record["requested"]["exposure_us"] *= 2
        sidecar.write_bytes(manifest_bytes(record))
    report = first_light.recover_first_light(interrupted)
    assert not report["frames"] and not report["session_verified"]
    assert any("image_0001.jpg" in issue for issue in report["issues"])
    assert not (interrupted / "observations/image_0001").exists()


def test_recovery_refuses_the_active_writer_and_reuses_a_committed_bundle(interrupted):
    with first_light.hold_run(interrupted):
        with pytest.raises(ValueError, match="still owns this run"):
            first_light.recover_first_light(interrupted)
    image = interrupted / "first-light/image_0001.jpg"
    bundle = interrupted / "observations/image_0001"
    bundle.parent.mkdir()
    observation, revision = publish_pi_observation(image, bundle, node_id=NODE, session_id="first-light", source=SOURCE)
    retained = (bundle / "latest.json").stat().st_ino
    report = first_light.recover_first_light(interrupted)
    assert report["frames"][0]["capture_id"] == observation["capture_id"]
    assert report["frames"][0]["manifest_sha256"] == revision
    assert (bundle / "latest.json").stat().st_ino == retained


def test_recovery_preserves_the_exact_survey_after_copying_the_run(tmp_path):
    directory = tmp_path / "original-run"
    coverage = {
        "schema": "wanda.fixed-fov/v1", "node_id": NODE, "provenance": "physical", "optics_setup_id": "first-light-optics",
        "manifest_sha256": "1" * 64, "image_sha256": "2" * 64, "field_of_view": SOURCE["field_of_view"],
        "optics_profile": {
            "pi_imaging": {"sensor_model": SOURCE["sensor"], "sensor_output_size_px": list(MODE[:2]),
                           "sensor_bit_depth": MODE[2], "scaler_crop_px": [0, 0, 96, 48],
                           "transform": {"hflip": False, "vflip": False, "transpose": False}},
            "image_size_px": list(MODE[:2]), "lens": SOURCE["lens"], "mirrored": False,
        },
    }
    raw = manifest_bytes(coverage)
    survey, source = tmp_path / "external-survey.json", tmp_path / "source-info.json"
    survey.write_bytes(raw)
    source.write_bytes(manifest_bytes({
        **SOURCE, "optics_setup_id": coverage["optics_setup_id"],
        "coverage_report": {"path": str(survey), "sha256": sha256(raw).hexdigest()},
    }))
    interrupt_capture(directory, source)
    copied = tmp_path / "copied-run"
    copytree(directory, copied)
    survey.unlink()
    assert (copied / first_light.COVERAGE).read_bytes() == raw
    report = first_light.recover_first_light(copied)
    frame, = report["frames"]
    assert frame["coverage_report_sha256"] == sha256(raw).hexdigest()
    assert report["field_of_view"] == SOURCE["field_of_view"]
    assert not (directory / first_light.REPORT_NAME).exists()
