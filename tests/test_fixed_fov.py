from hashlib import sha256
import json
import math
import subprocess
import sys

import numpy as np
import pytest

from camera.pi_still import save_still_evidence
from dev_tools.export_pi_observation import export_pi_observation
from dev_tools.measure_fixed_fov import measure_selection
from utils.observation import manifest_bytes


NODE = "wanda-fov-test"
SETUP = "fixed-optics-fixture"
SOURCE = {"kind": "simulated", "fixture_id": SETUP}
CENTER = [160, 140]


def marked_xy(bearing, radius):
    angle = math.radians(bearing)
    return [CENTER[0] + radius * math.cos(angle), CENTER[1] + radius * math.sin(angle)]


def survey(root, assembly="bare", *, obstructed=None):
    rays = []
    jpeg = root / f"{assembly}.jpg"
    pixels = np.full((280, 320, 3), 12, dtype=np.uint8)
    for bearing in range(0, 360, 45):
        clipped = bearing == obstructed
        visible = marked_xy(bearing, 92 if clipped else 110)
        ray = {
            "bearing_deg": bearing, "visible_xy": visible,
            "visible_altitude_deg": 12 if clipped else 0,
            "outside_altitude_deg": 10 if clipped else -2,
        }
        if not clipped:
            ray["horizon_xy"] = visible
        x, y = map(round, visible)
        pixels[y-1:y+2, x-1:x+2] = 240
        rays.append(ray)

    save_still_evidence(jpeg, pixels, {"ExposureTime": 100_000, "AnalogueGain": 1.0}, "2025-01-01T00:00:00Z", {})
    bundle = root / f"{assembly}-frame"
    observation = export_pi_observation(jpeg, bundle, node_id=NODE, source=SOURCE)
    return observation, {
        "node_id": NODE, "provenance": "simulated", "optics_setup_id": SETUP,
        "assembly": assembly, "survey_method": "Scripted surveyed targets", "zenith_xy": CENTER,
        "cross_ray_tolerance_px": 1, "rays": rays,
        "bundle": bundle.name, "manifest_sha256": sha256((bundle / "latest.json").read_bytes()).hexdigest(),
    }


def test_cli_pins_evidence_for_eight_visible_horizon_targets_and_exports_extent(tmp_path):
    observation, selection = survey(tmp_path)
    path = tmp_path / "survey.json"
    path.write_bytes(manifest_bytes(selection))
    process = subprocess.run([sys.executable, "-m", "dev_tools.measure_fixed_fov", str(path)], check=True, text=True, capture_output=True)
    report = json.loads(process.stdout)
    assert report["selection_sha256"] == sha256(path.read_bytes()).hexdigest()
    assert report["manifest_sha256"] == selection["manifest_sha256"]
    assert report["capture_id"] == observation["capture_id"]
    assert report["image_sha256"] == observation["image"]["sha256"]
    assert report["provenance"] == "simulated"
    assert report["horizon"]["all_eight_sampled_positions_visible"] is True
    assert report["horizon"]["radius_range_px"] == pytest.approx([110, 110])
    assert report["horizon"]["min_frame_margin_px"] == 29
    assert report["axes"]["horizontal"] == report["axes"]["vertical"] == {"visible_span_deg": 180, "outside_span_deg": 184}
    exported = export_pi_observation(
        tmp_path / "bare.jpg", tmp_path / "with-fov", node_id=NODE, source={**SOURCE, "field_of_view": report["field_of_view"]},
    )
    assert exported["field_of_view"] == report["field_of_view"]
    assert exported["capture_id"] == report["capture_id"]
    assert exported["image"]["sha256"] == report["image_sha256"]


def test_cover_trial_brackets_clipping_without_extrapolating_visibility(tmp_path):
    _, selection = survey(tmp_path, "enclosed", obstructed=90)
    report = measure_selection(tmp_path, selection)
    assert report["assembly"] == "enclosed"
    assert report["horizon"]["all_eight_sampled_positions_visible"] is False
    assert report["horizon"]["visible_bearings"] == 7
    assert report["axes"]["vertical"] == {"visible_span_deg": 168, "outside_span_deg": 172}
    assert report["field_of_view"]["vertical_deg"] == 168
    assert next(ray for ray in report["rays"] if ray["bearing_deg"] == 90)["horizon"] == "outside_bracket"

    four_rays = [ray for ray in selection["rays"] if ray["bearing_deg"] % 90 == 0]
    four_rays[0] = {key: value for key, value in four_rays[0].items() if key != "horizon_xy"}
    partial = measure_selection(tmp_path, {**selection, "rays": four_rays})
    assert partial["horizon"]["measured_bearings"] == 4
    assert partial["rays"][0]["horizon"] == "unrecorded"


def test_refuses_provenance_mismatch_unpinned_image_and_bad_survey_geometry(tmp_path):
    _, selection = survey(tmp_path, "enclosed", obstructed=0)
    with pytest.raises(ValueError, match="differs from the selected observation"):
        measure_selection(tmp_path, {**selection, "provenance": "physical"})
    with pytest.raises(ValueError, match="manifest does not match"):
        measure_selection(tmp_path, {**selection, "manifest_sha256": "0" * 64})
    rays = selection["rays"]
    with pytest.raises(ValueError, match="inconsistent with its altitude bracket"):
        measure_selection(tmp_path, {**selection, "rays": [{**rays[0], "horizon_xy": rays[0]["visible_xy"]}, *rays[1:]]})
    with pytest.raises(ValueError, match="on the marked image ray"):
        measure_selection(tmp_path, {**selection, "rays": [{**rays[0], "visible_xy": marked_xy(90, 100)}, *rays[1:]]})
    with pytest.raises(ValueError, match="more than once"):
        measure_selection(tmp_path, {**selection, "rays": [*rays, rays[0]]})
