from hashlib import sha256
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from dev_tools import record_pi_dark as dark
from tests.test_run_pi_first_light import EPOCH_NS, GAIN, MODE, SHUTTER, pi, run


def dark_request(hardware, **metadata):
    frame = Mock()
    frame.config = hardware.camera_configuration.return_value
    frame.make_array.return_value = np.zeros((12, 24, 3), dtype=np.uint8)
    frame.get_metadata.return_value = {
        "ExposureTime": SHUTTER - 100, "AnalogueGain": GAIN,
        "FrameWallClock": EPOCH_NS + 300_000_000, "ScalerCrop": (0, 0, 96, 48), **metadata,
    }
    hardware.capture_request.side_effect = [frame]
    return frame


def test_cli_pairs_dark_to_measured_light_controls_and_preserves_private_bytes(tmp_path, pi, monkeypatch):
    night, report = run(tmp_path, pi)
    capture = report["frames"][1]
    assert capture["exposure_us"] == SHUTTER - 100
    backend, hardware = pi
    frame = dark_request(hardware)
    monkeypatch.setitem(sys.modules, "camera.implementations.pi_camera", SimpleNamespace(PiCamera=backend))
    out = tmp_path / "dark"
    monkeypatch.setattr(sys, "argv", [
        "record_pi_dark", str(night), str(out), "--capture-id", capture["capture_id"],
        "--cover", "fixture cap", "--region", "2", "3", "7", "5",
    ])
    assert dark.main() == 0
    receipt = json.loads((out / dark.DARK_REPORT).read_bytes())
    assert receipt["matched"] and receipt["light"]["session_verified"]
    assert receipt["light"]["capture_id"] == capture["capture_id"]
    assert receipt["light"]["manifest_sha256"] == capture["manifest_sha256"]
    assert receipt["light"]["first_light_report_sha256"] == sha256((night / dark.LIGHT_REPORT).read_bytes()).hexdigest()
    assert receipt["light"]["camera_id"] == "/fixture/csi-0"
    assert receipt["requested_controls"]["exposure_us"] == SHUTTER - 100
    assert receipt["dark"]["pi_imaging"] == capture["pi_imaging"]
    assert receipt["dark"]["image"]["sha256"] == sha256((out / "dark.jpg").read_bytes()).hexdigest()
    assert receipt["dark"]["evidence_sha256"] == sha256((out / ".wanda-frame-dark.jpg.json").read_bytes()).hexdigest()
    assert receipt["light"]["jpeg_diagnostics"]["region_xywh_px"] == receipt["dark"]["jpeg_diagnostics"]["region_xywh_px"] == [2, 3, 7, 5]
    assert receipt["jpeg_comparison"] == {"identical_decoded_rgb": False, "light_minus_dark_median_luminance_code": 30}
    assert {path.name for path in out.iterdir()} == {"dark.jpg", ".wanda-frame-dark.jpg.json", dark.DARK_REPORT}
    assert hardware.capture_request.call_count == 3 and hardware.close.call_count == 2
    frame.release.assert_called_once_with()
    assert hardware.create_still_configuration.call_args.kwargs["sensor"] == {"output_size": MODE[:2], "bit_depth": MODE[2]}


@pytest.mark.parametrize(("metadata", "message"), [
    ({"AnalogueGain": 1.75}, "exposure and gain"),
    ({"ExposureTime": None}, "exposure and gain"),
    ({"ScalerCrop": (4, 2, 88, 44)}, "sensor mode, crop"),
])
def test_dark_with_different_readback_is_preserved_without_a_match(tmp_path, pi, metadata, message):
    night, report = run(tmp_path, pi)
    backend, hardware = pi
    frame = dark_request(hardware, **metadata)
    out = tmp_path / "dark"
    result = dark.record_dark(night, out, capture_id=report["frames"][1]["capture_id"], cover="fixture cap",
                              camera_factory=backend)
    assert not result["matched"] and message in result["issues"][0]
    assert result["dark"] is not None
    assert "jpeg_comparison" not in result
    assert (out / "dark.jpg").is_file()
    assert not (out / "latest.json").exists()
    frame.release.assert_called_once_with()


def test_dark_refuses_a_broken_original_link_before_opening_the_camera(tmp_path, pi):
    night, report = run(tmp_path, pi)
    original = night / "first-light/image_0002.jpg"
    original.write_bytes(original.read_bytes() + b"changed")
    backend, hardware = pi
    out = tmp_path / "dark"
    with pytest.raises(ValueError, match="JPEG bytes or dimensions"):
        dark.record_dark(night, out, capture_id=report["frames"][1]["capture_id"], cover="fixture cap",
                         camera_factory=backend)
    assert not out.exists() and hardware.capture_request.call_count == 2


def test_dark_wrong_camera_is_closed_without_an_additional_exposure(tmp_path, pi):
    night, report = run(tmp_path, pi)
    backend, hardware = pi
    hardware.camera.id = "/fixture/other"
    result = dark.record_dark(night, tmp_path / "dark", capture_id=report["frames"][1]["capture_id"],
                              cover="fixture cap", camera_factory=backend)
    assert not result["matched"] and result["dark"] is None
    assert "different camera" in result["issues"][0]
    assert hardware.capture_request.call_count == 2 and hardware.close.call_count == 2


def test_exact_light_dark_pixels_are_reported_without_changing_the_controls_match(tmp_path, pi):
    night, report = run(tmp_path, pi)
    backend, hardware = pi
    frame = dark_request(hardware)
    frame.make_array.return_value = np.full((12, 24, 3), 30, dtype=np.uint8)
    result = dark.record_dark(night, tmp_path / "dark", capture_id=report["frames"][1]["capture_id"],
                              cover="fixture cap", camera_factory=backend)
    assert result["matched"]
    assert result["jpeg_comparison"] == {"identical_decoded_rgb": True, "light_minus_dark_median_luminance_code": 0}
