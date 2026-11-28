from hashlib import sha256
import json
import subprocess
import sys

import numpy as np
import pytest

from camera.pi_still import save_still_evidence
from dev_tools.export_pi_observation import export_pi_observation
from dev_tools.measure_mount_astrometry import measure_selection
from utils.observation import manifest_bytes


pytest.importorskip("astropy", reason="mount astrometry requires the optional Astropy dependency")
from astropy.io import fits
from astropy.wcs import WCS


NODE = "wanda-astrometry-fixture"
SIMULATED = {"kind": "simulated", "fixture_id": "astrometry-test"}
EPOCH_NS = 1_735_689_600_000_000_000


def frame(root, name, ra, second, *, source=SIMULATED, timed=True, imagew=10, dec=0):
    jpeg = root / f"{name}.jpg"
    evidence = {"AnalogueGain": 1.5, "ExposureTime": 500_000}
    if timed:
        evidence["FrameWallClock"] = EPOCH_NS + second * 10**9
    save_still_evidence(
        jpeg, np.full((8, 10, 3), 12, dtype=np.uint8), evidence, f"2025-01-01T00:00:{second:02}.600Z", {},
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
