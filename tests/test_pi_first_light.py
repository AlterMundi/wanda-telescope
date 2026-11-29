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


def test_ladder_detects_repeated_pixels_across_distinct_jpegs(tmp_path, monkeypatch, capsys):
    original = tmp_path / "100000.jpg"
    Image.new("RGB", (32, 16), 0).save(original)
    raw = original.read_bytes()
    # A JPEG comment changes the encoded bytes but leaves the image unchanged.
    (tmp_path / "200000.jpg").write_bytes(raw[:2] + b"\xff\xfe\x00\x04ok" + raw[2:])
    Image.new("RGB", (32, 16), (255, 255, 255)).save(tmp_path / "400000.jpg")
    for exposure in (100_000, 200_000, 400_000):
        (tmp_path / f"{exposure}.json").write_text(json.dumps({"ExposureTime": exposure, "AnalogueGain": 1.25}))
    monkeypatch.setattr(sys, "argv", ["check", str(tmp_path), "100000", "200000", "400000", "--region", "3", "2", "5", "4"])
    assert main() == 0
    report = json.loads(capsys.readouterr().out)
    first, second, third = report["frames"]
    assert first["image"]["sha256"] != second["image"]["sha256"]
    assert report["duplicate_decoded_frame_groups_us"] == [[100_000, 200_000]]
    dark = first["jpeg_diagnostics"]
    assert dark == second["jpeg_diagnostics"] and dark["region_xywh_px"] == [3, 2, 5, 4]
    assert dark["occupied_luminance_codes"] == 1 and dark["zero_luminance_fraction"] == 1
    assert dark["luminance_quantiles_code"] == {"p01": 0, "p50": 0, "p99": 0}
    bright = third["jpeg_diagnostics"]
    assert bright["max_luminance_fraction"] == 1 and bright["luminance_quantiles_code"]["p50"] == 255


def test_luminance_region_coordinates_are_checked_without_losing_valid_metadata(tmp_path):
    jpeg = tmp_path / "100000.jpg"
    Image.new("RGB", (12, 8)).save(jpeg)
    (tmp_path / "100000.json").write_text('{"ExposureTime":100000,"AnalogueGain":1}')
    report = read_pair(tmp_path, 100_000, (10, 5, 6, 2))
    assert report["issues"] == ["jpeg_region_invalid"] and report["within_tolerance"] is True
    assert report["image"]["sha256"] == sha256(jpeg.read_bytes()).hexdigest() and report["jpeg_diagnostics"] is None
