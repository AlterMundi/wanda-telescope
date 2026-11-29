from hashlib import sha256
import json
import sys
from types import SimpleNamespace

import pytest

from dev_tools import check_pi_camera, run_pi_first_light
from tests.test_run_pi_first_light import GAIN, MODE, NODE, SHUTTER, SOURCE, pi
from utils.observation import manifest_bytes


LISTING = b"""Available cameras
-----------------
0 : stub-sensor [96x48 12-bit RGGB] (/fixture/csi-0)
    Modes: 'SRGGB12_CSI2P' : 24x12 [30.00 fps - (0, 0)/96x48 crop]
                            96x48 [10.00 fps - (0, 0)/96x48 crop]
           'SRGGB10' : 24x12 [80.00 fps - (6, 4)/48x24 crop]
"""
TWO_CAMERAS = LISTING + b"""1 : stub-sensor [96x48] (/fixture/csi-1)
    Modes: 'SRGGB10' : 24x12 [80.00 fps - (6, 4)/48x24 crop]
"""


def test_native_listing_preserves_index_and_distinguishes_cameras_with_the_same_model():
    with pytest.raises(ValueError, match="Select one exact libcamera ID"):
        check_pi_camera.select_camera(TWO_CAMERAS)
    selected = check_pi_camera.select_camera(TWO_CAMERAS, "/fixture/csi-0", MODE)
    assert selected["rpicam_index"] == 0 and selected["camera_id"] == "/fixture/csi-0"
    assert selected["listing_sha256"] == sha256(TWO_CAMERAS).hexdigest()
    assert selected["selected_still_mode"] == [24, 12, 12]
    assert selected["modes"][-1] == {"size_px": [24, 12], "bit_depth": 10, "format": "SRGGB10",
                                   "max_fps": 80, "native_reported_crop_px": [6, 4, 48, 24]}
    assert check_pi_camera.select_camera(TWO_CAMERAS, "/fixture/csi-1", (24, 12, 10))["rpicam_index"] == 1
    with pytest.raises(ValueError, match="size and bit depth are absent"):
        check_pi_camera.select_camera(TWO_CAMERAS, "/fixture/csi-1", MODE)


@pytest.mark.parametrize(("raw", "message"), [
    (b"No cameras available!\n", "No native camera inventory"),
    (LISTING + LISTING, "duplicate camera"),
    (LISTING + b"           'SRGGB12' : 24x12 [25.00 fps - (0, 0)/96x48 crop]\n", "different crops or rates"),
])
def test_native_selection_refuses_absent_duplicate_or_ambiguous_inventory(raw, message):
    with pytest.raises(ValueError, match=message):
        check_pi_camera.select_camera(raw, "/fixture/csi-0", MODE)


def test_native_pi5_compressed_format_uses_picamera2_depth():
    raw = LISTING.replace(b"'SRGGB12_CSI2P'", b"'SRGGB16_PISP_COMP1'")
    selected = check_pi_camera.select_camera(raw, still_mode=(24, 12, 16))
    assert selected["modes"][0]["bit_depth"] == 16


def test_probe_uses_the_production_pi_config_and_releases_the_device_without_exposure(pi):
    backend, hardware = pi
    selected = check_pi_camera.select_camera(LISTING, still_mode=MODE)
    report = check_pi_camera.probe_configuration(selected, camera_type=backend)
    assert report["opened_camera_id"] == "/fixture/csi-0" and report["sensor"] == SOURCE["sensor"]
    assert report["negotiated_still_mode"] == list(MODE)
    assert report["reported_control_ranges"]["ExposureTime"] == (100, 25_000_000)
    assert report["reported_focus_controls"] == [] and report["reported_lens_position_range"] is None
    hardware.start.assert_not_called()
    hardware.capture_request.assert_not_called()
    hardware.close.assert_called_once_with()


def test_probe_refuses_a_different_opened_identity_and_closes_the_device(pi):
    backend, hardware = pi
    hardware.camera_properties = {"Model": "different-sensor"}
    with pytest.raises(ValueError, match="different from the native selection"):
        check_pi_camera.probe_configuration(check_pi_camera.select_camera(LISTING, still_mode=MODE), camera_type=backend)
    hardware.start.assert_not_called()
    hardware.close.assert_called_once_with()


def test_first_light_cli_binds_the_native_listing_without_using_a_camera_index(tmp_path, pi, monkeypatch):
    backend, hardware = pi
    driver = sys.modules["picamera2"].Picamera2
    driver.global_camera_info.return_value.insert(0, {"Model": SOURCE["sensor"], "Id": "/fixture/other"})
    monkeypatch.setitem(sys.modules, "camera.implementations.pi_camera", SimpleNamespace(PiCamera=backend))
    monkeypatch.delenv("WANDA_PI_CAMERA_ID", raising=False)
    monkeypatch.setenv("WANDA_PI_STILL_MODE", "24:12:12")
    listing, source, output = (tmp_path / name for name in ("listing.txt", "source.json", "first-light-output"))
    listing.write_bytes(LISTING)
    source.write_bytes(manifest_bytes(SOURCE))
    args = ["run_pi_first_light", str(output), "--source-info", str(source), "--node-id", NODE,
            "--exposure-us", str(SHUTTER), "--gain", str(GAIN), "--rpicam-listing", str(listing)]
    monkeypatch.setattr(sys, "argv", args)
    assert run_pi_first_light.main() == 0
    report = json.loads((output / run_pi_first_light.REPORT_NAME).read_bytes())
    native = report["native_camera_selection"]
    assert native["listing_sha256"] == sha256(LISTING).hexdigest()
    assert report["native_inventory"]["source"] == "saved-listing"
    assert (output / run_pi_first_light.NATIVE_LISTING).read_bytes() == LISTING
    assert report["opened_camera_id"] == native["camera_id"] == "/fixture/csi-0"
    assert native["rpicam_index"] == 0
    driver.assert_called_once_with(camera_num=1)
    assert report["selected_still_mode"] == native["selected_still_mode"] == list(MODE)
    assert report["session_verified"] and hardware.capture_request.call_count == 2


def test_native_selection_rejects_mismatched_source_before_creating_a_run(tmp_path):
    selected = check_pi_camera.select_camera(LISTING, still_mode=MODE)
    directory = tmp_path / "must-not-exist"
    with pytest.raises(ValueError, match="native inventory sensor does not match"):
        run_pi_first_light.run_first_light(directory, source={**SOURCE, "sensor": "other"},
            node_id=NODE, session_id="night", exposure_us=SHUTTER, gain=GAIN, native_selection=selected)
    assert not directory.exists()


def fake_rpicam(tmp_path, monkeypatch, script):
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    program = binary_dir / "rpicam-still"
    program.write_text("#!" + sys.executable + "\nimport sys\nassert sys.argv[1:] == ['--list-cameras']\n" + script)
    program.chmod(0o700)
    monkeypatch.setenv("PATH", str(binary_dir))
    return program


def test_native_inventory_retains_exact_output_and_bounds_its_process(tmp_path, monkeypatch):
    program = fake_rpicam(tmp_path, monkeypatch, "sys.stdout.buffer.write(b'capture output\\n')\n"
                         "sys.stderr.buffer.write(b'native message\\n')\nsys.exit(7)\n")
    result = check_pi_camera.capture_inventory()
    assert result.executable == str(program) and result.outcome == "exited" and result.exit_code == 7
    assert (result.stdout, result.stderr) == (b"capture output\n", b"native message\n")
    monkeypatch.setattr(check_pi_camera, "MAX_LISTING_BYTES", 128)
    program.write_text(f"#!{sys.executable}\nimport sys\nsys.stdout.buffer.write(b'x' * 1024)\n")
    result = check_pi_camera.capture_inventory()
    assert result.outcome == "output_limit" and result.stdout == b"x" * 128
    program.write_text(f"#!{sys.executable}\nfrom time import sleep\nsleep(10)\n")
    result = check_pi_camera.capture_inventory(timeout_s=0.2)
    assert result.outcome == "timeout" and result.exit_code is not None and result.exit_code < 0


def test_native_inventory_reports_missing_executable_separately_from_stderr(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    result = check_pi_camera.capture_inventory()
    assert result.outcome == "unavailable" and result.exit_code is None
    assert result.launch_error and result.stdout == result.stderr == b""


def test_live_camera_check_records_native_modes_and_only_advertised_focus_controls(tmp_path, pi, monkeypatch, capsys):
    backend, hardware = pi
    program = fake_rpicam(tmp_path, monkeypatch, f"sys.stdout.buffer.write({LISTING!r})\n"
                         "sys.stderr.buffer.write(b'fixture diagnostic\\n')\n")
    hardware.camera_controls.update(AfMode=(0, 2, 0), LensPosition=(0.0, 8.0, 1.0))
    monkeypatch.setitem(sys.modules, "camera.implementations.pi_camera", SimpleNamespace(PiCamera=backend))
    monkeypatch.setattr(sys, "argv", ["check_pi_camera", "--live", "--configure", "--camera-id", "/fixture/csi-0",
                                     "--still-mode", "24:12:12"])
    assert check_pi_camera.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["native"]["listing_sha256"] == sha256(LISTING).hexdigest()
    assert report["native_inventory"] == {
        "executable": str(program), "exit_code": 0, "outcome": "exited", "stdout": LISTING.decode(),
        "stderr": "fixture diagnostic\n", "stdout_sha256": sha256(LISTING).hexdigest(),
        "stderr_sha256": sha256(b"fixture diagnostic\n").hexdigest(),
    }
    config = report["wanda_configuration"]
    assert config["reported_focus_controls"] == ["AfMode", "LensPosition"]
    assert config["reported_lens_position_range"] == [0.0, 8.0]
    hardware.start.assert_not_called()
    hardware.capture_request.assert_not_called()
    hardware.close.assert_called_once_with()


@pytest.mark.parametrize(("requested_us", "gain", "planned_us", "planned_gain", "expected_status"), [
    (3_000_000, 1.25, 3_000_000, 1.25, 0),
    (5_000_000, 1.25, 4_000_000, 1.25, 2),
    (3_000_000, 9.0, 3_000_000, 8.0, 2),
])
def test_camera_check_compares_exact_profile_without_setting_manual_controls(
    tmp_path, pi, monkeypatch, capsys, requested_us, gain, planned_us, planned_gain, expected_status
):
    backend, hardware = pi
    fake_rpicam(tmp_path, monkeypatch, f"sys.stdout.buffer.write({LISTING!r})\n")
    # The startup mode and the capture configuration can advertise different limits.
    startup_config = hardware.create_still_configuration.return_value
    capture_config = {**startup_config, "controls": {"FrameDurationLimits": (100, 4_000_000)}}
    hardware.create_still_configuration.side_effect = [startup_config, capture_config]
    monkeypatch.setitem(sys.modules, "camera.implementations.pi_camera", SimpleNamespace(PiCamera=backend))
    monkeypatch.setattr(sys, "argv", [
        "check_pi_camera", "--live", "--configure", "--camera-id", "/fixture/csi-0", "--still-mode", "24:12:12",
        "--exposure-us", str(requested_us), "--gain", str(gain),
    ])

    assert check_pi_camera.main() == expected_status
    report = json.loads(capsys.readouterr().out)
    config = report["wanda_configuration"]
    assert config["reported_control_ranges"]["ExposureTime"] == [100, 25_000_000]
    assert config["manual_profile"] == {
        "requested": {"exposure_mode": "manual", "exposure_us": requested_us, "analogue_gain": gain,
                      "exposure_tolerance_us": 0, "analogue_gain_tolerance": 0},
        "configured_frame_ceiling_us": 4_000_000,
        "planned_controls": {"AeEnable": False, "ExposureTime": planned_us, "AnalogueGain": planned_gain},
        "applicable": expected_status == 0,
    }
    assert ("error" in report) == (expected_status == 2)
    for call in hardware.set_controls.call_args_list:
        assert call.args == ({"AeEnable": True},)
    hardware.start.assert_not_called()
    hardware.capture_request.assert_not_called()
    hardware.close.assert_called_once_with()


@pytest.mark.parametrize(("stdout", "status", "expected"), [
    (b"No cameras available!\n", 0, "No native camera inventory"),
    (b"", 7, "Native camera enumeration failed"),
    (b"", None, "rpicam-still is unavailable"),
])
def test_live_camera_check_prints_an_actionable_report_before_exposure(tmp_path, pi, monkeypatch, capsys,
                                                                stdout, status, expected):
    if status is None:
        monkeypatch.setenv("PATH", str(tmp_path))
    else:
        fake_rpicam(tmp_path, monkeypatch, f"sys.stdout.buffer.write({stdout!r})\n"
                    f"sys.stderr.write('camera probe failed\\n')\nsys.exit({status})\n")
    monkeypatch.setattr(sys, "argv", ["check_pi_camera", "--live", "--configure", "--still-mode", "24:12:12"])
    assert check_pi_camera.main() == 2
    report = json.loads(capsys.readouterr().out)
    assert expected in report["error"] and "wanda_configuration" not in report
    native = report["native_inventory"]
    assert native["exit_code"] == status and native["stdout"] == stdout.decode()
    assert native["stderr"] == ("" if status is None else "camera probe failed\n")
    sys.modules["picamera2"].Picamera2.assert_not_called()


def cli_probe(root, backend, monkeypatch):
    output = root / "run"
    source = root / "source.json"
    source.write_bytes(manifest_bytes(SOURCE))
    monkeypatch.setitem(sys.modules, "camera.implementations.pi_camera", SimpleNamespace(PiCamera=backend))
    monkeypatch.setattr(sys, "argv", [
        "run_pi_first_light", str(output), "--source-info", str(source), "--node-id", NODE,
        "--exposure-us", str(SHUTTER), "--gain", str(GAIN), "--probe-native",
        "--camera-id", "/fixture/csi-0", "--still-mode", "24:12:12",
    ])
    return output


def test_one_command_retains_native_inventory_then_uses_it_for_capture(tmp_path, monkeypatch, pi):
    fake_rpicam(tmp_path, monkeypatch, f"sys.stdout.buffer.write({TWO_CAMERAS!r})\n"
                "sys.stderr.buffer.write(b'fixture diagnostic\\n')\n")
    backend, hardware = pi
    output = cli_probe(tmp_path, backend, monkeypatch)
    assert run_pi_first_light.main() == 0
    report_path = output / run_pi_first_light.REPORT_NAME
    report = json.loads(report_path.read_bytes())
    raw, messages = (output / name for name in (run_pi_first_light.NATIVE_LISTING, run_pi_first_light.NATIVE_MESSAGES))
    assert raw.read_bytes() == TWO_CAMERAS and messages.read_bytes() == b"fixture diagnostic\n"
    assert report["native_inventory"]["exit_code"] == 0 and report["native_inventory"]["stdout_sha256"] == sha256(TWO_CAMERAS).hexdigest()
    assert report["native_camera_selection"]["camera_id"] == report["opened_camera_id"] == "/fixture/csi-0"
    assert report["selected_still_mode"] == list(MODE) and hardware.capture_request.call_count == 2
    report_path.unlink()
    raw.write_bytes(TWO_CAMERAS + b"changed")
    with pytest.raises(ValueError, match="retained camera inventory"):
        run_pi_first_light.recover_first_light(output)
    raw.write_bytes(TWO_CAMERAS)
    recovered = run_pi_first_light.recover_first_light(output)
    assert len(recovered["frames"]) == 2 and not recovered["session_verified"]
    assert hardware.capture_request.call_count == 2


@pytest.mark.parametrize(("listing", "status", "diagnosis"), [
    (b"", 6, "Native camera enumeration failed"),
    (b"No cameras available!\n", 0, "No native camera inventory"),
    (LISTING.replace(b"stub-sensor", b"unselected-sensor"), 0, "sensor does not match the source information"),
])
def test_live_probe_preserves_failure_without_opening_camera(tmp_path, monkeypatch, pi, listing, status, diagnosis):
    fake_rpicam(tmp_path, monkeypatch, f"sys.stdout.buffer.write({listing!r})\n"
                f"sys.stderr.write('fixture camera message\\n')\nsys.exit({status})\n")
    backend, hardware = pi
    output = cli_probe(tmp_path, backend, monkeypatch)
    assert run_pi_first_light.main() == 2
    report = json.loads((output / run_pi_first_light.REPORT_NAME).read_bytes())
    assert diagnosis in report["issues"][0] and not report["session_verified"] and report["frames"] == []
    assert report["native_inventory"]["exit_code"] == status
    assert (output / run_pi_first_light.NATIVE_LISTING).read_bytes() == listing
    assert (output / run_pi_first_light.NATIVE_MESSAGES).read_bytes() == b"fixture camera message\n"
    assert not (output / run_pi_first_light.ADMISSION).exists()
    hardware.capture_request.assert_not_called()
    sys.modules["picamera2"].Picamera2.assert_not_called()
