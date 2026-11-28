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
