from hashlib import sha256
import json
import sys

from PIL import Image

from dev_tools.check_pi_first_light import main, read_pair


def test_reports_decoded_image_and_measured_exposure_without_assuming_requested_value(tmp_path):
    jpeg = tmp_path / "1000000.jpg"
    Image.new("RGB", (32, 18)).save(jpeg)
    metadata = tmp_path / "1000000.json"
    metadata.write_text('{"ExposureTime": 800000, "AnalogueGain": 1.125}')

    result = read_pair(tmp_path, 1_000_000)

    assert result["issues"] == []
    assert result["exposure_us"] == 800_000
    assert result["analogue_gain"] == 1.125
    assert result["delta_us"] == -200_000
    assert result["within_tolerance"] is False
    assert result["image"]["width_px"] == 32 and result["image"]["height_px"] == 18
    assert result["image"]["sha256"] == sha256(jpeg.read_bytes()).hexdigest()
    assert result["metadata"]["sha256"] == sha256(metadata.read_bytes()).hexdigest()


def test_command_keeps_partial_results_and_flags_missing_or_invalid_artifacts(tmp_path, monkeypatch, capsys):
    Image.new("RGB", (16, 9)).save(tmp_path / "100000.jpg")
    (tmp_path / "100000.json").write_text('{"ExposureTime": 100091, "AnalogueGain": 1.0}')
    (tmp_path / "1000000.jpg").write_bytes(b"not a jpeg")
    (tmp_path / "1000000.json").write_text('{"ExposureTime": null, "AnalogueGain": true}')
    (tmp_path / "5000000.json").write_text("[]")
    monkeypatch.setattr(sys, "argv", ["check_pi_first_light", str(tmp_path)])

    assert main() == 1

    evidence = json.loads(capsys.readouterr().out)
    assert evidence["schema"] == "wanda.pi-bench-readback/v1"
    first, second, third, fourth, fifth = evidence["frames"]
    assert first["issues"] == [] and first["within_tolerance"] is True
    assert second["image"] is second["exposure_us"] is second["analogue_gain"] is None
    assert second["issues"] == [
        "jpeg_invalid", "exposure_readback_missing_or_invalid", "gain_readback_missing_or_invalid",
    ]
    assert third["issues"] == ["jpeg_missing", "metadata_invalid"]
    assert fourth["issues"] == fifth["issues"] == ["jpeg_missing", "metadata_missing"]
