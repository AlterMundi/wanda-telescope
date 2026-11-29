from hashlib import sha256
import json
import math
import subprocess
import sys

import numpy as np
import pytest

from camera.pi_still import save_still_evidence
from dev_tools.export_pi_observation import export_pi_observation
from dev_tools.measure_mount_trails import measure_selection, measure_series
from utils.observation import manifest_bytes


NODE = "wanda-trail-fixture"
SOURCE = {"kind": "simulated", "fixture_id": "trail-test"}


def archive(root, name, image, exposure, source=SOURCE, *, dng=None, start_s=0):
    jpeg = root / f"{name}.jpg"
    staged = None
    if dng is not None:
        staged = root / f"{name}-staged.dng"
        staged.write_bytes(dng)
    save_still_evidence(
        jpeg, image,
        {"AnalogueGain": 1.0, "ExposureTime": exposure, "FrameWallClock": 1_735_689_600_000_000_000 + start_s * 10**9},
        "2025-01-01T00:02:00Z", {}, raw_dng=staged,
    )
    bundle = root / name
    export_pi_observation(jpeg, bundle, node_id=NODE, source=source)
    selection = {"bundle": name, "manifest_sha256": sha256((bundle / "latest.json").read_bytes()).hexdigest()}
    if dng is not None:
        selection["pi_evidence"] = f".wanda-frame-{name}.jpg.json"
    return selection


def synthetic_samples(centers, widths, trail, angle, peak, background):
    y, x = np.mgrid[:96, :96]
    image = np.full(x.shape, background, dtype=float)
    for (cx, cy), (sigma_x, sigma_y) in zip(centers, widths):
        steps = (np.arange(65) - 32) / 65 * trail
        for step in steps:
            dx, dy = x - cx - step * math.cos(angle), y - cy - step * math.sin(angle)
            image += peak / len(steps) * np.exp(-0.5 * ((dx / sigma_x)**2 + (dy / sigma_y)**2))
    return image


def synthetic_image(centers, widths, trail=0, angle=0, peak=200):
    image = synthetic_samples(centers, widths, trail, angle, peak, 24)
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


def series_selection(root, lengths):
    pytest.importorskip("astropy", reason="field separation requires a plate solution")
    from astropy.io import fits
    from astropy.wcs import WCS

    centers = [(26.3, 25.8), (66.6, 36.3), (43.2, 65.8)]
    widths = [(1.35, 1.5), (1.5, 1.25), (1.6, 1.6)]
    pointings = []
    for index, length in enumerate((0, *lengths)):
        directory = root / f"field-{index}"
        directory.mkdir()
        pair = {
            "node_id": NODE, "provenance": "simulated", "aperture_radius_px": 7,
            "short": archive(directory, "short", synthetic_image(centers, widths), 500_000, start_s=2 * index),
            "long": archive(directory, "long", synthetic_image(centers, widths, length, 0.65),
                            60_000_000 if index else 1_000_000, start_s=2 * index + 1),
            "stars": [{"id": f"star-{star}", "short_xy": list(xy), "long_xy": list(xy)} for star, xy in enumerate(centers)],
        }
        raw = manifest_bytes(pair)
        path = directory / "pair.json"
        path.write_bytes(raw)
        item = {"path": path.relative_to(root).as_posix(), "sha256": sha256(raw).hexdigest()}
        if index:
            wcs = WCS(naxis=2)
            wcs.wcs.crpix = [48.5, 48.5]
            wcs.wcs.crval = [20.0 * index, 0]
            wcs.wcs.cd = [[-0.001, 0], [0, 0.001]]
            wcs.wcs.ctype = ["RA---TAN", "DEC--TAN"]
            header = wcs.to_header()
            header["IMAGEW"], header["IMAGEH"] = 96, 96
            solution = directory / "long.wcs"
            fits.PrimaryHDU(header=header).writeto(solution)
            item.update(wcs=solution.name, wcs_sha256=sha256(solution.read_bytes()).hexdigest())
        pointings.append(item)
    return {
        "schema": "wanda.mount-trails-series-selection/v1", "node_id": NODE, "provenance": "simulated",
        "criteria": {"min_long_exposure_us": 60_000_000, "max_control_exposure_us": 2_000_000,
                     "max_trail_px": 1.0, "calibration_uncertainty_px": 0.4, "min_field_separation_deg": 10},
        "controls": pointings[:1], "fields": pointings[1:],
    }


@pytest.mark.parametrize("lengths, exit_code", [([0, 0, 0, 0, 0], 0), ([0, 0, 0, 1, 3], 2)])
def test_series_cli_distinguishes_within_limit_inconclusive_and_excess_trailing(tmp_path, lengths, exit_code):
    trial = series_selection(tmp_path, lengths)
    path = tmp_path / "series.json"
    path.write_bytes(manifest_bytes(trial))
    process = subprocess.run([sys.executable, "-m", "dev_tools.measure_mount_trails", str(path)],
                             capture_output=True, text=True, timeout=15)
    assert process.returncode == exit_code, process.stderr
    report = json.loads(process.stdout)
    assert report["selection_sha256"] == sha256(path.read_bytes()).hexdigest()
    assert report["provenance"] == "simulated" and report["control_floor_px"] == 0
    assert report["trails_series_pass"] is (exit_code == 0)
    assert report["minimum_field_separation_deg"] == pytest.approx(20)
    expected = ["within_limit"] * 5 if exit_code == 0 else ["within_limit"] * 3 + ["inconclusive", "above_limit"]
    assert [field["state"] for field in report["fields"]] == expected


def test_series_uses_the_control_floor_and_requires_distinct_exposures_and_sky_fields(tmp_path):
    trial = series_selection(tmp_path, [0, 0, 0, 0, 0])
    ref = trial["controls"][0]
    path = tmp_path / ref["path"]
    pair = json.loads(path.read_bytes())
    centers = [star["long_xy"] for star in pair["stars"]]
    broadened = synthetic_image(centers, [(1.35, 1.5), (1.5, 1.25), (1.6, 1.6)], 1, 0.65)
    pair["long"] = archive(path.parent, "uncertain-control", broadened, 1_000_000, start_s=40)
    raw = manifest_bytes(pair)
    path.write_bytes(raw)
    ref["sha256"] = sha256(raw).hexdigest()
    result = measure_series(tmp_path, trial)
    assert result["measurement_allowance_px"] == result["control_floor_px"] > 1
    assert not result["trails_series_pass"] and result["checks"]["fields_separated"]

    first, second = trial["fields"][:2]
    field_path = tmp_path / second["path"]
    duplicate_center = (tmp_path / first["path"]).parent / first["wcs"]
    raw = duplicate_center.read_bytes()
    (field_path.parent / second["wcs"]).write_bytes(raw)
    second["wcs_sha256"] = sha256(raw).hexdigest()
    assert not measure_series(tmp_path, trial)["checks"]["fields_separated"]
    trial["fields"][1] = first
    with pytest.raises(ValueError, match="distinct comparison exposures"):
        measure_series(tmp_path, trial)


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


def encode_bayer(pixels, exposure, *, bits=12, order="RGGB"):
    from pidng.camdefs import Picamera2Camera
    from pidng.core import PICAM2DNG

    height, width = pixels.shape
    fmt = {"size": (width, height), "format": f"S{order}{bits}", "stride": 2 * width, "framesize": pixels.nbytes}
    metadata = {
        "SensorBlackLevels": (2048,) * 4, "ExposureTime": exposure,
        "AnalogueGain": 1.0, "DigitalGain": 1.0, "SensorTimestamp": exposure,
        "ColourGains": (1.0, 1.0), "ColourCorrectionMatrix": (1, 0, 0, 0, 1, 0, 0, 0, 1),
    }
    encoder = PICAM2DNG(Picamera2Camera(fmt, metadata))
    encoder.options(compress=False)
    return bytes(encoder.convert(pixels.view(np.uint8)))


def raw_trial(root, length, *, bits=12, long_order="RGGB"):
    centers = [(26.3, 25.8), (66.6, 36.3), (43.2, 65.8)]
    shifted = [(x + 2.4, y - 1.2) for x, y in centers]
    widths = [(1.55, 1.6), (1.5, 1.45), (1.6, 1.6)]
    short = synthetic_samples(centers, widths, 0, 0, 3000, 160)
    long = synthetic_samples(shifted, widths, length, math.radians(40), 3000, 160)
    jpeg = np.full((48, 48, 3), 24, dtype=np.uint8)
    return {
        "node_id": NODE, "provenance": "simulated", "media": "dng", "aperture_radius_px": 7,
        "short": archive(root, "short", jpeg, 500_000, dng=encode_bayer(np.rint(short).astype(np.uint16), 500_000, bits=bits)),
        "long": archive(root, "long", jpeg, 60_000_000, dng=encode_bayer(
            np.rint(long).astype(np.uint16), 60_000_000, bits=bits, order=long_order,
        )),
        "stars": [{"id": f"star-{i}", "short_xy": list(a), "long_xy": list(b)} for i, (a, b) in enumerate(zip(centers, shifted))],
    }


@pytest.mark.parametrize("bits,length", [(12, 0), (12, 1), (16, 1)])
def test_dng_measurement_reads_native_bayer_samples_through_libraw(tmp_path, bits, length):
    pytest.importorskip("rawpy")
    pytest.importorskip("pidng")
    trial = raw_trial(tmp_path, length, bits=bits)
    selection_path = tmp_path / "trial.json"
    selection_path.write_bytes(manifest_bytes(trial))
    process = subprocess.run(
        [sys.executable, "-m", "dev_tools.measure_mount_trails", str(selection_path)],
        check=True, capture_output=True, text=True,
    )
    report = json.loads(process.stdout)
    assert report["pixel_grid"] == "visible-bayer-green-sites"
    assert report["long"]["exposure_us"] == 60_000_000
    raw = report["long"]["raw"]
    assert raw["size_px"] == [96, 96]
    assert raw["bayer_pattern"] == "RGGB"
    assert raw["sha256"] == sha256((tmp_path / ".wanda-frame-long.jpg.dng").read_bytes()).hexdigest()
    assert raw["evidence_sha256"] == sha256((tmp_path / trial["long"]["pi_evidence"]).read_bytes()).hexdigest()
    if length:
        assert report["median_equivalent_trail_px"] == pytest.approx(1, abs=0.07)
        np.testing.assert_allclose([star["axis_deg_mod_180"] for star in report["stars"]], 40, atol=2)
    else:
        assert report["median_equivalent_trail_px"] < 0.15


def test_dng_refuses_changed_evidence_changed_bytes_and_different_bayer_grids(tmp_path):
    pytest.importorskip("rawpy")
    pytest.importorskip("pidng")
    trial = raw_trial(tmp_path, 1, long_order="BGGR")
    with pytest.raises(ValueError, match="same pixel grid"):
        measure_selection(tmp_path, trial)
    with pytest.raises(ValueError, match="does not match the selected observation"):
        measure_selection(tmp_path, {**trial, "long": {**trial["long"], "pi_evidence": trial["short"]["pi_evidence"]}})
    raw = tmp_path / ".wanda-frame-long.jpg.dng"
    contents = raw.read_bytes()
    raw.write_bytes(contents[:-1] + bytes([contents[-1] ^ 0x01]))
    with pytest.raises(ValueError, match="DNG bytes do not match"):
        measure_selection(tmp_path, trial)


def test_dng_rejects_saturation_and_mismatched_exposure_readback(tmp_path):
    pytest.importorskip("rawpy")
    pytest.importorskip("pidng")
    trial = raw_trial(tmp_path, 1)
    x, y = trial["stars"][0]["long_xy"]
    saturated = np.full((96, 96), 160, dtype=np.uint16)
    saturated[int(y):int(y) + 2, int(x):int(x) + 2] = 4095
    trial["long"] = archive(tmp_path, "clipped", np.full((48, 48, 3), 24, dtype=np.uint8), 60_000_000, dng=encode_bayer(saturated, 60_000_000))
    with pytest.raises(ValueError, match="near-saturated"):
        measure_selection(tmp_path, trial)

    manifest_path = tmp_path / "clipped/latest.json"
    observation = json.loads(manifest_path.read_bytes())
    observation["exposure_us"] -= 100_000
    manifest = manifest_bytes(observation)
    manifest_path.write_bytes(manifest)
    trial["long"]["manifest_sha256"] = sha256(manifest).hexdigest()
    with pytest.raises(ValueError, match="times or controls do not match"):
        measure_selection(tmp_path, trial)
