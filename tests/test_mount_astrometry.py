from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import math
import subprocess
import sys

import numpy as np
import pytest

from camera.pi_still import save_still_evidence
from dev_tools.export_pi_observation import export_pi_observation
from dev_tools.measure_mount_astrometry import exposure_midpoint, measure_drive_error, measure_selection
from mount.equatorial_bench import SIDEREAL_RATE_DEG_S
from tests.test_mount_tracking_rate import run_trial, snapshot, time_at, tracking_fixture
from utils.observation import manifest_bytes


pytest.importorskip("astropy", reason="mount astrometry requires the optional Astropy dependency")
from astropy.io import fits
from astropy.wcs import WCS


NODE = "wanda-astrometry-fixture"
SIMULATED = {"kind": "simulated", "fixture_id": "astrometry-test"}
EPOCH_NS = 1_735_689_600_000_000_000


def frame(root, name, ra, second, *, source=SIMULATED, timed=True, imagew=10, dec=0, exposure_us=500_000):
    jpeg = root / f"{name}.jpg"
    evidence = {"AnalogueGain": 1.5, "ExposureTime": exposure_us}
    if timed:
        evidence["FrameWallClock"] = EPOCH_NS + second * 10**9
    received = datetime.fromtimestamp(EPOCH_NS // 10**9 + second, timezone.utc) + timedelta(microseconds=exposure_us + 100_000)
    save_still_evidence(
        jpeg, np.full((8, 10, 3), 12, dtype=np.uint8), evidence, received.isoformat(), {},
    )
    bundle = root / name
    export_pi_observation(jpeg, bundle, node_id=NODE, source=source)

    wcs = WCS(naxis=2)
    wcs.wcs.crpix = [5.5, 4.5]
    wcs.wcs.crval = [ra, dec]
    wcs.wcs.cd = [[-0.001, 0.0], [0.0, 0.001]]
    wcs.wcs.ctype = ["RA---TAN", "DEC--TAN"]
    wcs.wcs.radesys = "ICRS"
    header = wcs.to_header()
    header["IMAGEW"], header["IMAGEH"] = float(imagew), 8.0
    solution = root / f"{name}.wcs"
    fits.PrimaryHDU(header=header).writeto(solution)
    return {
        "bundle": name, "manifest_sha256": sha256((bundle / "latest.json").read_bytes()).hexdigest(),
        "wcs": solution.name, "wcs_sha256": sha256(solution.read_bytes()).hexdigest(),
    }


def test_cli_measures_pointing_and_drift_across_ra_wrap(tmp_path):
    first = frame(tmp_path, "first", 359.999, 0)
    second = frame(tmp_path, "second", 0.001, 10)
    selection = tmp_path / "trial.json"
    selection.write_bytes(manifest_bytes({
        "node_id": NODE, "provenance": "simulated",
        "pointing": [{**first, "target_icrs_deg": [359.998, 0]}],
        "tracking": [{"id": "bench-run", "frames": [first, second]}],
    }))
    process = subprocess.run(
        [sys.executable, "-m", "dev_tools.measure_mount_astrometry", str(selection)],
        check=True, capture_output=True, text=True,
    )
    result = json.loads(process.stdout)
    assert result["schema"] == "wanda.mount-astrometry/v1"
    assert result["provenance"] == "simulated"
    assert result["selection_sha256"] == sha256(selection.read_bytes()).hexdigest()
    assert result["max_pointing_error_arcsec"] == pytest.approx(3.6)
    pointing = result["pointing"][0]
    assert pointing["center_icrs_deg"] == pytest.approx([359.999, 0])
    assert pointing["center_scale_xy_arcsec_per_px"] == pytest.approx([3.6, 3.6])
    assert pointing["positive_wcs_y_position_angle_deg"] == pytest.approx(0.0, abs=1e-6)
    assert pointing["manifest_sha256"] == first["manifest_sha256"]
    assert pointing["wcs_sha256"] == first["wcs_sha256"]
    manifest = json.loads((tmp_path / "first" / "latest.json").read_bytes())
    assert pointing["capture_id"] == manifest["capture_id"]
    assert pointing["image_sha256"] == manifest["image"]["sha256"]
    run = result["tracking"][0]
    assert run["elapsed_s"] == 10
    assert run["max_reference_displacement_px"] == pytest.approx(2)
    assert run["peak_to_peak_east_north_arcsec"] == pytest.approx([7.2, 0], abs=1e-6)
    assert run["samples"][0]["midpoint_utc"] == "2025-01-01T00:00:00.250000Z"
    assert run["samples"][1]["reference_sky_offset_xy_px"] == pytest.approx([2, 0], abs=1e-8)
    assert run["samples"][1]["boresight_displacement_arcsec"] == pytest.approx(7.2)


def test_rejects_changed_wcs_and_wrong_dimensions(tmp_path):
    selected = frame(tmp_path, "wrong-size", 0.001, 10, imagew=11)
    trial = {"node_id": NODE, "provenance": "simulated"}
    target = {**selected, "target_icrs_deg": [0.001, 0]}
    with pytest.raises(ValueError, match="IMAGEW/IMAGEH"):
        measure_selection(tmp_path, {**trial, "pointing": [target]})
    target["wcs_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="WCS bytes do not match"):
        measure_selection(tmp_path, {**trial, "pointing": [target]})


def test_tracking_refuses_mixed_provenance_and_missing_sensor_time(tmp_path):
    first = frame(tmp_path, "first", 359.999, 0)
    not_timed = frame(tmp_path, "not-timed", 0.001, 10, timed=False)
    physical_label = frame(tmp_path, "other-provenance", 0.001, 10, source={
        "kind": "physical", "sensor": "test sensor", "lens": "test lens", "clock_source": "test clock",
    })
    for second, message in ((not_timed, "UTC exposure start"), (physical_label, "provenance differs")):
        with pytest.raises(ValueError, match=message):
            measure_selection(tmp_path, {
                "node_id": NODE, "provenance": "simulated", "tracking": [{"id": "trial", "frames": [first, second]}],
            })


def test_full_exposure_must_finish_before_image_receipt():
    observation = {"provenance": {"kind": "simulated"}, "started_at_utc": time_at(0),
                   "completed_at_utc": time_at(1.5), "exposure_us": 2_000_000}
    with pytest.raises(ValueError, match="full tracking exposure must finish"):
        exposure_midpoint(observation)


def test_tracking_refuses_out_of_order_captures_and_different_sky_field(tmp_path):
    first = frame(tmp_path, "first", 359.999, 0)
    second = frame(tmp_path, "second", 0.001, 10)
    other_field = frame(tmp_path, "other-field", 90, 20)
    for frames, message in (
        ([second, first], "strictly increasing"), ([first, first], "distinct captures"),
        ([first, other_field], "reference center must be visible"),
    ):
        with pytest.raises(ValueError, match=message):
            measure_selection(tmp_path, {
                "node_id": NODE, "provenance": "simulated", "tracking": [{"id": "trial", "frames": frames}],
            })


DRIVE_PERIOD = {"period_s": 20, "period_source": "Synthetic independent drive index marks"}


def drive_trial(root, *, changed_cycle=False):
    frames = []
    for index, second in enumerate(range(0, 49, 3)):
        duration = (0.5, 2, 2.5)[index % 3]
        midpoint = second + duration / 2
        omega = math.tau / DRIVE_PERIOD["period_s"]
        half_window = omega * duration / 2
        average = math.sin(half_window) / half_window
        east = 4.5 * midpoint / 60 + average * (2.8 * math.sin(omega * midpoint) + 1.4 * math.cos(omega * midpoint))
        north = -2.1 * midpoint / 60 + average * (0.4 * math.sin(omega * midpoint))
        if changed_cycle and second >= 30:
            east += 1.2
        frames.append(frame(root, f"drive-{index}", (359.9999 + east / 3600) % 360, second,
                            dec=north / 3600, exposure_us=int(duration * 1_000_000)))
    return {"node_id": NODE, "provenance": "simulated",
            "tracking": [{"id": "two-drive-periods", "frames": frames, "drive_period": DRIVE_PERIOD}]}


@pytest.fixture
def tracked_sky(tmp_path):
    sky = drive_trial(tmp_path)
    mechanical = tracking_fixture(tmp_path)
    mechanical.update(
        node_id=NODE, exposures=sky["tracking"][0]["frames"],
        samples=[{**snapshot(tmp_path, second), "mechanical_deg": {"ra": second * SIDEREAL_RATE_DEG_S, "dec": 4}}
                 for second in range(-5, 116, 30)],
    )
    process, _ = run_trial(tmp_path, mechanical)
    assert process.returncode == 0, process.stderr
    raw = process.stdout.encode()
    report = tmp_path / "mechanical-report.json"
    report.write_bytes(raw)
    sky["tracking"][0]["mechanical_tracking"] = {
        "path": report.name, "sha256": sha256(raw).hexdigest(), "assembly_id": mechanical["assembly_id"],
        "pier_side": mechanical["pier_side"],
    }
    return sky, report


def test_cli_binds_sky_drift_to_exact_exposures_in_the_mechanical_tracking_run(tmp_path, tracked_sky):
    selection, report = tracked_sky
    path = tmp_path / "bound-sky.json"
    path.write_bytes(manifest_bytes(selection))
    run = subprocess.run([sys.executable, "-m", "dev_tools.measure_mount_astrometry", str(path)], check=True,
                         capture_output=True, text=True, timeout=15)
    result = json.loads(run.stdout)["tracking"][0]
    assert result["mechanical_tracking"] == {
        "report_sha256": sha256(report.read_bytes()).hexdigest(), "assembly_id": "wanda-stop-fixture", "pier_side": "east",
        "qualified_sample_interval_utc": [time_at(-4.95), time_at(114.95)], "matched_exposure_count": 17,
    }
    assert result["drive_model"]["fit"]["drift_east_north_arcsec_per_min"] == pytest.approx([4.5, -2.1], abs=1e-5)


@pytest.mark.parametrize(("change", "message"), [
    ("failed_run", "passing mechanical tracking report"), ("other_side", "assembly and pier side"),
    ("other_revision", "exact exposure pinned"), ("edited_shutter_interval", "match its timing"),
    ("too_late", "within the mechanical tracking samples"),
])
def test_sky_frames_cannot_borrow_mechanical_tracking_evidence(tmp_path, tracked_sky, change, message):
    selection, report = tracked_sky
    altered = json.loads(report.read_bytes())
    if change == "failed_run":
        altered["tracking_rate_pass"] = False
    elif change == "other_side":
        altered["pier_side"] = "west"
    elif change == "other_revision":
        altered["exposures"][0]["manifest_sha256"] = "f" * 64
    elif change == "edited_shutter_interval":
        altered["exposures"][0]["exposure_interval_utc"][1] = time_at(0.4)
    else:
        altered["samples"][0]["measured_at_utc"] = time_at(1)
    raw = manifest_bytes(altered)
    report.write_bytes(raw)
    selection["tracking"][0]["mechanical_tracking"]["sha256"] = sha256(raw).hexdigest()
    with pytest.raises(ValueError, match=message):
        measure_selection(tmp_path, selection)


def test_drive_fit_recovers_drift_and_fundamental_with_different_exposure_lengths(tmp_path):
    trial = drive_trial(tmp_path)
    path = tmp_path / "drive-trial.json"
    path.write_bytes(manifest_bytes(trial))
    run = subprocess.run([sys.executable, "-m", "dev_tools.measure_mount_astrometry", str(path)], check=True,
                         capture_output=True, text=True, timeout=15)
    result = json.loads(run.stdout)
    report = result["tracking"][0]["drive_model"]
    fit = report["fit"]

    assert report["findings"] == [] and report["elapsed_periods"] > 2
    assert report["longest_exposure_s"] == 2.5
    assert report["period_source"] == DRIVE_PERIOD["period_source"]
    assert fit["drift_east_north_arcsec_per_min"] == pytest.approx([4.5, -2.1], abs=1e-5)
    assert fit["fundamental_peak_to_peak_east_north_arcsec"] == pytest.approx([2 * math.hypot(2.8, 1.4), 0.8], abs=1e-5)
    assert max(fit["residual_rms_east_north_arcsec"]) < 1e-5
    assert max(fit["held_out_final_period_rms_east_north_arcsec"]) < 1e-5
    assert fit["held_out_samples"] >= 4
    assert result["selection_sha256"] == sha256(path.read_bytes()).hexdigest()


def test_drive_fit_reports_later_cycle_that_does_not_repeat(tmp_path):
    result = measure_selection(tmp_path, drive_trial(tmp_path, changed_cycle=True))
    fit = result["tracking"][0]["drive_model"]["fit"]
    assert fit["held_out_final_period_rms_east_north_arcsec"][0] > 0.8


def test_drive_fit_withholds_coefficients_for_short_or_sparse_coverage(tmp_path):
    trial = drive_trial(tmp_path)
    run = trial["tracking"][0]
    original = run["frames"]
    run["frames"] = original[:7]
    short = measure_selection(tmp_path, trial)["tracking"][0]
    assert short["drive_model"]["fit"] is None
    assert len(short["samples"]) == 7
    assert "The time span covers fewer than two selected periods" in short["drive_model"]["findings"]
    run["frames"] = original[:3] + original[5:]
    sparse = measure_selection(tmp_path, trial)["tracking"][0]["drive_model"]
    assert sparse["fit"] is None
    assert "A gap between observations exceeds one quarter of the selected period" in sparse["findings"]


def test_drive_fit_requires_an_independent_period_and_short_exposures():
    samples = [{"elapsed_s": t, "exposure_us": 6_000_000, "boresight_offset_east_north_arcsec": [0, 0]}
               for t in range(0, 49, 3)]
    long = measure_drive_error(samples, DRIVE_PERIOD)
    assert long["fit"] is None
    assert "An exposure exceeds one quarter of the selected period" in long["findings"]
    with pytest.raises(ValueError, match="independent source"):
        measure_drive_error(samples, {"period_s": 20})


def test_tracking_refuses_a_changed_optical_setup(tmp_path):
    first = frame(tmp_path, "first", 0.001, 0)
    second = frame(tmp_path, "second", 0.001, 10, source={**SIMULATED, "optics_setup_id": "changed"})
    with pytest.raises(ValueError, match="unchanged optical setup"):
        measure_selection(tmp_path, {"node_id": NODE, "provenance": "simulated",
                                    "tracking": [{"id": "trial", "frames": [first, second]}]})


def test_tracking_allows_distinct_sky_solutions_on_the_same_pixel_grid(tmp_path):
    first = frame(tmp_path, "first", 0.001, 0)
    second = frame(tmp_path, "second", 0.0011, 10)
    path = tmp_path / "second/latest.json"
    data = json.loads(path.read_bytes())
    data["orientation"]["sky_solution"] = {"rotation_deg": 2}
    raw = manifest_bytes(data)
    path.write_bytes(raw)
    second["manifest_sha256"] = sha256(raw).hexdigest()
    selection = {"node_id": NODE, "provenance": "simulated", "tracking": [{"id": "trial", "frames": [first, second]}]}
    assert len(measure_selection(tmp_path, selection)["tracking"][0]["samples"]) == 2
