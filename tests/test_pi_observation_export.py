from hashlib import sha256
import json

import cv2
import numpy as np
import pytest

from camera.pi_still import save_still_evidence
from dev_tools.export_pi_observation import export_pi_observation, select_times


SIMULATED = {"kind": "simulated", "fixture_id": "pi-export-test"}


def test_export_reuses_exact_bytes_and_stable_id_without_claiming_live_preview(tmp_path):
    jpeg = tmp_path / "fixture.jpg"
    save_still_evidence(
        jpeg, np.full((12, 16, 3), 12, dtype=np.uint8),
        {"ExposureTime": 83_000, "AnalogueGain": 1.25, "FrameWallClock": 1_735_689_600_000_000_000},
        "2025-01-01T00:00:00.140+00:00", {},
    )
    first = tmp_path / "bundle"
    second = tmp_path / "repeat"
    selection = {"node_id": "wanda-pi-fixture", "session_id": "bench-session", "source": SIMULATED}
    first_observation = export_pi_observation(jpeg, first, **selection)
    second_observation = export_pi_observation(jpeg, second, **selection)
    assert first_observation == second_observation
    assert (first / "latest.json").read_bytes() == (second / "latest.json").read_bytes()
    assert first_observation["exposure_us"] == 83_000
    assert first_observation["analogue_gain"] == 1.25
    assert first_observation["started_at_utc"] == "2025-01-01T00:00:00Z"
    assert first_observation["completed_at_utc"] == "2025-01-01T00:00:00.140000Z"
    assert first_observation["provenance"]["kind"] == "simulated"
    assert first_observation["provenance"]["controls"] == "simulated-values"
    image = first_observation["image"]
    assert (first / image["path"]).read_bytes() == jpeg.read_bytes()
    assert image["sha256"] == sha256(jpeg.read_bytes()).hexdigest()
    assert (image["width_px"], image["height_px"]) == (16, 12)
    status = json.loads((first / "status.json").read_bytes())
    assert status["camera_ready"] is False
    assert status["mode"] == "fixture"
    assert status["latest_capture_id"] == first_observation["capture_id"]
    assert status["session"]["total_images"] is None
    assert not (first / "preview.json").exists()


def test_rejects_a_changed_jpeg_without_writing_an_archive(tmp_path):
    jpeg = tmp_path / "fixture.jpg"
    save_still_evidence(jpeg, np.zeros((8, 8, 3), dtype=np.uint8), {}, "2025-01-01T00:00:00Z", {})
    assert cv2.imwrite(str(jpeg), np.full((8, 8, 3), 21, dtype=np.uint8))
    target = tmp_path / "bundle"
    with pytest.raises(ValueError, match="do not match"):
        export_pi_observation(jpeg, target, node_id="wanda-pi-fixture", source=SIMULATED)
    assert not target.exists()


def test_reported_physical_source_keeps_unknown_timing_and_controls_explicit(tmp_path):
    jpeg = tmp_path / "fixture.jpg"
    save_still_evidence(jpeg, np.zeros((8, 8, 3), dtype=np.uint8), {}, "2025-01-01T00:00:00Z", {})
    target = tmp_path / "bundle"
    physical_selection = {
        "kind": "physical", "sensor": "test sensor", "lens": "test lens", "clock_source": "test clock",
        "field_of_view": {"horizontal_deg": 92.0, "vertical_deg": 65.0, "method": "test target"},
    }
    with pytest.raises(ValueError, match="sensor, lens and clock source"):
        export_pi_observation(jpeg, target, node_id="wanda-pi-test", source={"kind": "physical"})
    observation = export_pi_observation(jpeg, target, node_id="wanda-pi-test", source=physical_selection)
    assert observation["started_at_utc"] is None
    assert observation["exposure_us"] is observation["analogue_gain"] is None
    assert observation["field_of_view"] == physical_selection["field_of_view"]
    assert observation["orientation"]["sky_solution"] is None
    assert observation["provenance"]["identification"] == "operator-reported"
    assert observation["provenance"]["clock"] == "node-receipt-utc"
    assert json.loads((target / "status.json").read_bytes())["mode"] == "recorded"


@pytest.mark.parametrize("wall_clock, exposure", [
    (1_735_689_660_000_000, 60_000_000),  # Old build emitted microseconds.
    (1_735_689_659_900_000_000, 60_000_000),  # Start would be before this trigger.
    (1_735_689_661_000_000_000, 60_000_000),  # Readout would be after the receipt.
    (1_735_689_660_000_000_000, None),
])
def test_invalid_raspberry_pi_wall_time_preserves_only_the_receipt(wall_clock, exposure):
    record = {
        "frame_received_at_utc": "2025-01-01T00:01:00.050000Z",
        "frame_wall_clock_ns": wall_clock, "exposure_us": exposure,
        "raspberry_pi_timing": {
            "frame_wall_clock_reference": "first-pixel-readout", "earliest_start_utc_ns": 1_735_689_600_000_000_000,
        },
    }
    assert select_times(record) == (None, "2025-01-01T00:01:00.050000Z")
