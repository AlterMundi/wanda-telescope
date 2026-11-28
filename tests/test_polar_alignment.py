from hashlib import sha256
import json
import math
import subprocess
import sys

import numpy as np
import pytest

from dev_tools.measure_polar_alignment import measure_alignment, site_frames
from utils.observation import manifest_bytes


pytest.importorskip("astropy", reason="polar alignment requires the optional Astropy dependency")
from astropy import units as u
from astropy.coordinates import AltAz, CIRS, SkyCoord
from astropy.time import Time
from astropy.utils import iers
from tests.test_mount_astrometry import NODE, frame


CRITERIA = {
    "min_sweep_deg": 50, "max_dec_excursion_deg": 0.02, "max_phase_residual_deg": 0.04,
    "max_circle_residual_arcsec": 25, "max_axis_spread_arcsec": 30, "max_polar_error_arcsec": 30,
}
ATMOSPHERE = {"pressure_hpa": 950, "temperature_c": 14, "relative_humidity": 0.4, "wavelength_um": 0.6}
ALT_ERROR, AZ_ERROR = -0.22, 0.31


def make_selection(root, *, latitude=-31.5, atmosphere=None, off_arc=0, offset_alt=ALT_ERROR, offset_az=AZ_ERROR):
    site = {"latitude_deg": latitude, "longitude_deg": -58, "height_m": 450}
    _, location, local = site_frames(site, atmosphere)
    times = Time([f"2025-01-01T00:00:{second:02}.250Z" for second in range(0, 51, 10)], scale="utc")
    with iers.conf.set_temp("auto_download", False):
        pole_sky = SkyCoord(ra=0 * u.deg, dec=math.copysign(90, latitude) * u.deg,
                            frame=CIRS(location=location, obstime=times[0]))
        pole = pole_sky.transform_to(AltAz(location=location, obstime=times[0]))
        axis = SkyCoord(alt=pole.alt + offset_alt * u.deg, az=pole.az + offset_az * u.deg,
                        frame=local.replicate_without_data(obstime=times[0])).cartesian.xyz.value
        tangent = np.cross(axis, [0, 1, 0])
        tangent /= np.linalg.norm(tangent)
        sideways = np.cross(axis, tangent)
        frames = []
        for index, (shot, ra) in enumerate(zip(times, (-48, -29, -10, 9, 28, 47))):
            offset = math.radians(10 + (off_arc if index == 2 else 0))
            phase = math.radians(ra)
            direction = axis * math.cos(offset) + (tangent * math.cos(phase) + sideways * math.sin(phase)) * math.sin(offset)
            x, y, z = direction
            sky = SkyCoord(alt=math.asin(z) * u.rad, az=math.atan2(y, x) * u.rad,
                           frame=local.replicate_without_data(obstime=shot)).icrs
            selected = frame(root, f"frame-{index}", sky.ra.deg, index * 10, dec=sky.dec.deg)
            frames.append({**selected, "mechanical_deg": {"ra": ra, "dec": -15}})
    return {"node_id": NODE, "provenance": "simulated", "site": site, "atmosphere": atmosphere,
            "criteria": dict(CRITERIA), "frames": frames}


@pytest.mark.parametrize("latitude, atmosphere", [(-31.5, None), (43.5, ATMOSPHERE)])
def test_recovers_a_known_axis_in_both_hemispheres(tmp_path, latitude, atmosphere):
    selection = make_selection(tmp_path, latitude=latitude, atmosphere=atmosphere)
    result = measure_alignment(tmp_path, selection)

    assert result["input_provenance"] == "simulated"
    assert result["pole"] == ("south" if latitude < 0 else "north")
    assert result["pole_alt_az_deg"][0] == pytest.approx(abs(latitude), abs=0.005)
    azimuth = result["pole_alt_az_deg"][1]
    assert min(abs(azimuth - (180 if latitude < 0 else angle)) for angle in (0, 360)) < 0.005
    assert result["refraction_applied"] is (atmosphere is not None)
    assert result["pole_minus_axis_alt_az_deg"] == pytest.approx([-ALT_ERROR, -AZ_ERROR], abs=0.0003)
    assert 900 < result["polar_error_arcsec"] < 1500
    assert result["max_circle_residual_arcsec"] < 0.1
    assert result["max_ra_phase_disagreement_deg"] < 0.0001
    assert result["mechanical_ra_sweep_deg"] == 95
    assert not result["passed"] and result["findings"] == ["Estimated polar error exceeds the selected tolerance"]
    assert result["samples"][0]["wcs_sha256"] == selection["frames"][0]["wcs_sha256"]


def test_detects_an_off_arc_frame_and_movement_on_dec(tmp_path):
    selection = make_selection(tmp_path, off_arc=0.15)
    selection["frames"][2]["mechanical_deg"]["dec"] = -15.2
    result = measure_alignment(tmp_path, selection)

    assert not result["passed"]
    assert "DEC moved beyond the selected tolerance" in result["findings"]
    assert "Sky positions do not fit the selected circle residual" in result["findings"]
    assert "Omitting individual observations changes the estimated axis too much" in result["findings"]


def test_rejects_inadequate_and_stale_observation_evidence(tmp_path):
    selection = make_selection(tmp_path)
    with pytest.raises(ValueError, match="at least four"):
        measure_alignment(tmp_path, {**selection, "frames": selection["frames"][:3]})
    with pytest.raises(ValueError, match="strictly increasing"):
        measure_alignment(tmp_path, {**selection, "frames": selection["frames"][::-1]})
    selection["frames"][0]["wcs_sha256"] = "f" * 64
    with pytest.raises(ValueError, match="bytes do not match"):
        measure_alignment(tmp_path, selection)


def test_rejects_a_different_optical_setup_even_with_the_same_pixel_grid(tmp_path):
    selection = make_selection(tmp_path)
    selected = selection["frames"][3]
    manifest = tmp_path / selected["bundle"] / "latest.json"
    record = json.loads(manifest.read_bytes())
    record["provenance"]["optics_setup_id"] = "moved-lens"
    raw = manifest_bytes(record)
    manifest.write_bytes(raw)
    selected["manifest_sha256"] = sha256(raw).hexdigest()
    with pytest.raises(ValueError, match="unchanged optical setup"):
        measure_alignment(tmp_path, selection)


@pytest.mark.parametrize("offset, exit_code", [(ALT_ERROR, 2), (0.001, 0)])
def test_cli_pins_selection_and_checks_polar_error(tmp_path, offset, exit_code):
    selection = make_selection(tmp_path, offset_alt=offset, offset_az=offset)
    path = tmp_path / "trial.json"
    raw = manifest_bytes(selection)
    path.write_bytes(raw)
    run = subprocess.run([sys.executable, "-m", "dev_tools.measure_polar_alignment", str(path)],
                         text=True, capture_output=True, timeout=20)
    assert run.returncode == exit_code, run.stderr
    result = json.loads(run.stdout)
    assert result["selection_sha256"] == sha256(raw).hexdigest()
    assert result["input_provenance"] == "simulated" and result["passed"] is (exit_code == 0)
