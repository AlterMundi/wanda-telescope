from hashlib import sha256
import json
import math
import subprocess
import sys

import numpy as np
import pytest

from camera.pi_still import save_still_evidence
from dev_tools.export_pi_observation import export_pi_observation
from dev_tools.measure_mount_trails import measure_selection
from utils.observation import manifest_bytes


NODE = "wanda-trail-fixture"
SOURCE = {"kind": "simulated", "fixture_id": "trail-test"}


def archive(root, name, image, exposure, source=SOURCE):
    jpeg = root / f"{name}.jpg"
    save_still_evidence(
        jpeg, image,
        {"AnalogueGain": 1.0, "ExposureTime": exposure, "FrameWallClock": 1_735_689_600_000_000_000},
        "2025-01-01T00:02:00Z", {},
    )
    bundle = root / name
    export_pi_observation(jpeg, bundle, node_id=NODE, source=source)
    return {"bundle": name, "manifest_sha256": sha256((bundle / "latest.json").read_bytes()).hexdigest()}


def synthetic_image(centers, widths, trail=0, angle=0, peak=200):
    y, x = np.mgrid[:96, :96]
    image = np.full(x.shape, 24.0)
    for (cx, cy), (sigma_x, sigma_y) in zip(centers, widths):
        steps = (np.arange(65) - 32) / 65 * trail
        for step in steps:
            dx, dy = x - cx - step * math.cos(angle), y - cy - step * math.sin(angle)
            image += peak / len(steps) * np.exp(-0.5 * ((dx / sigma_x)**2 + (dy / sigma_y)**2))
    return np.repeat(np.clip(np.rint(image), 0, 255).astype(np.uint8)[..., None], 3, axis=2)


def selection(root, trail, angle, *, long_widths=None, short_centers=None, long_centers=None):
    short_centers = short_centers or [(26.3, 25.8), (66.6, 36.3), (43.2, 65.8)]
    long_centers = long_centers or [(x + 2.4, y - 1.2) for x, y in short_centers]
    widths = [(1.35, 1.5), (1.5, 1.25), (1.6, 1.6)]
    return {
        "node_id": NODE, "provenance": "simulated", "aperture_radius_px": 7,
        "short": archive(root, "short", synthetic_image(short_centers, widths), 500_000),
        "long": archive(root, "long", synthetic_image(long_centers, long_widths or widths, trail, angle), 60_000_000),
        "stars": [
            {"id": f"star-{index}", "short_xy": list(short), "long_xy": list(long)}
            for index, (short, long) in enumerate(zip(short_centers, long_centers), start=1)
        ],
    }


def test_cli_recovers_a_rotated_three_pixel_trail_despite_a_frame_shift(tmp_path):
    trial = selection(tmp_path, 3, math.radians(37))
    path = tmp_path / "trial.json"
    path.write_bytes(manifest_bytes(trial))
    output = subprocess.run(
        [sys.executable, "-m", "dev_tools.measure_mount_trails", str(path)],
        check=True, capture_output=True, text=True,
    )
    result = json.loads(output.stdout)
    assert result["schema"] == "wanda.mount-trails/v1"
    assert result["provenance"] == "simulated"
    assert result["selection_sha256"] == sha256(path.read_bytes()).hexdigest()
    assert result["long"]["manifest_sha256"] == trial["long"]["manifest_sha256"]
    assert result["long"]["image_sha256"] == json.loads((tmp_path / "long/latest.json").read_bytes())["image"]["sha256"]
    assert result["long"]["exposure_us"] == 60_000_000
    assert result["median_equivalent_trail_px"] == pytest.approx(3, abs=0.25)
    for star in result["stars"]:
        assert star["equivalent_trail_px"] == pytest.approx(3, abs=0.25)
        assert star["axis_deg_mod_180"] == pytest.approx(37, abs=5)
        assert star["long_centroid_xy"] == pytest.approx(star["long_xy"], abs=0.15)
        assert star["long_core_fit_rms_fraction_of_peak"] < 0.02


@pytest.mark.parametrize("angle", [0, 30, 65, 90, 130])
def test_one_pixel_trail_at_different_angles(tmp_path, angle):
    trail = measure_selection(tmp_path, selection(tmp_path, 1, math.radians(angle)))
    assert trail["median_equivalent_trail_px"] == pytest.approx(1, abs=0.25)


def test_jpeg_controls_with_shift_and_isotropic_defocus(tmp_path):
    shift_root = tmp_path / "shift"
    shift_root.mkdir()
    shift = measure_selection(shift_root, selection(shift_root, 0, 0))
    assert shift["median_equivalent_trail_px"] < 0.65

    reference_root = tmp_path / "reference"
    reference_root.mkdir()
    widths = [(1.35, 1.5), (1.5, 1.25), (1.6, 1.6)]
    defocused = [(math.sqrt(x*x + 0.6), math.sqrt(y*y + 0.6)) for x, y in widths]
    reference = measure_selection(reference_root, selection(reference_root, 0, 0, long_widths=defocused))
    assert reference["median_equivalent_trail_px"] < 0.7
    assert all(star["variance_change_minor_major_px2"][0] > 0.3 for star in reference["stars"])


def test_refuses_bad_positions_provenance_and_unpinned_bundles(tmp_path):
    trial = selection(tmp_path, 3, 0)
    with pytest.raises(ValueError, match="selected revision"):
        measure_selection(tmp_path, {**trial, "long": {**trial["long"], "manifest_sha256": "0" * 64}})
    with pytest.raises(ValueError, match="provenance differs"):
        measure_selection(tmp_path, {**trial, "provenance": "physical"})
    first = trial["stars"][0]
    with pytest.raises(ValueError, match="must fit inside"):
        measure_selection(tmp_path, {**trial, "stars": [{**first, "long_xy": [1, 2]}]})
    with pytest.raises(ValueError, match="insufficient signal"):
        measure_selection(tmp_path, {**trial, "stars": [{**first, "long_xy": [75, 75]}]})
    with pytest.raises(ValueError, match="non-overlapping"):
        measure_selection(tmp_path, {**trial, "stars": [first, {**first, "id": "other"}]})


def test_refuses_clipped_starlight(tmp_path):
    trial = selection(tmp_path, 3, 0)
    x, y = trial["stars"][0]["long_xy"]
    trial["long"] = archive(tmp_path, "clipped", synthetic_image([(x, y)], [(1.8, 1.8)], peak=300), 60_000_000)
    with pytest.raises(ValueError, match="near-saturated"):
        measure_selection(tmp_path, trial)
