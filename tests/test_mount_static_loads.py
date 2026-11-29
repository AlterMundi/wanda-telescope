from copy import deepcopy
from hashlib import sha256
import json
import math
from pathlib import Path
import subprocess
import sys

import numpy as np
import pytest

from mount.static_loads import GRAVITY_M_S2, check_static_loads


MOUNT = Path(__file__).resolve().parents[1] / "mount"
ENVELOPE = MOUNT / "envelope-example.json"
TRIAL = MOUNT / "load-example.json"


def rotate_x(angle):
    c, s = math.cos(angle), math.sin(angle)
    return np.array([[1, 0, 0], [0, c, -s], [0, s, c]])


def rotate_z(angle):
    c, s = math.cos(angle), math.sin(angle)
    return np.array([[c, -s, 0], [s, c, 0], [0, 0, 1]])


def world_frame_torques(envelope, trial, ra, dec):
    tilt = rotate_x(math.radians(envelope["pole_elevation_deg"] - 90))
    carrier_frame = tilt @ rotate_z(math.radians(ra))
    head_frame = carrier_frame @ rotate_x(math.radians(dec))
    gravity = np.array([0, 0, -GRAVITY_M_S2])
    dec_offset = np.array([0, *envelope.get("dec_axis_offset_yz_mm", [0, 0])]) / 1000
    pivot = carrier_frame @ dec_offset
    weight = {**trial["counterweight"], "center_of_mass_mm": [-envelope["counterweight_mm"][2], 0, 0]}
    ra_torque, dec_torque = 0.0, 0.0
    for group, body in [("ra", weight), *((item["moves_with"], item) for item in trial["components"])]:
        home = np.array(body["center_of_mass_mm"]) / 1000
        center = carrier_frame @ home if group == "ra" else pivot + head_frame @ (home - dec_offset)
        force = body["mass_kg"] * gravity
        ra_torque += np.cross(center, force) @ tilt[:, 2]
        if group == "dec":
            dec_torque += np.cross(center - pivot, force) @ carrier_frame[:, 0]
    return ra_torque, dec_torque


@pytest.mark.parametrize("dec_offset", (None, [35, -27]))
def test_continuous_extrema_match_a_world_frame_calculation_on_asymmetric_travel(dec_offset):
    envelope = {**json.loads(ENVELOPE.read_bytes()), "ra_range_deg": [-71, 122], "dec_range_deg": [-35, 157]}
    if dec_offset is not None:
        envelope["dec_axis_offset_yz_mm"] = dec_offset
    trial = json.loads(TRIAL.read_bytes())
    report = check_static_loads(envelope, trial)
    assert report.get("dec_axis_offset_yz_mm") == dec_offset
    samples = np.array([
        world_frame_torques(envelope, trial, ra, dec)
        for ra in np.linspace(*envelope["ra_range_deg"], 40)
        for dec in np.linspace(*envelope["dec_range_deg"], 44)
    ])
    for index, axis in enumerate(("ra", "dec")):
        result = report[axis]
        minimum, maximum = result["nominal_gravity_range_nm"]
        assert minimum <= samples[:, index].min() + 1e-12
        assert maximum >= samples[:, index].max() - 1e-12
        assert minimum == pytest.approx(samples[:, index].min(), abs=0.002)
        assert maximum == pytest.approx(samples[:, index].max(), abs=0.002)
        pose = result["nominal_peak_pose_deg"]
        independent_peak = abs(world_frame_torques(envelope, trial, pose["ra"], pose["dec"])[index])
        assert independent_peak == pytest.approx(result["nominal_peak_gravity_torque_nm"])
        assert result["static_torque_upper_bound_nm"] > independent_peak


def test_balanced_axes_still_support_the_actual_weight():
    envelope = json.loads(ENVELOPE.read_bytes())
    trial = json.loads(TRIAL.read_bytes())
    movable, carrier = trial["components"]
    movable["center_of_mass_mm"] = [120, 0, 0]
    carrier["center_of_mass_mm"] = [0, 0, 30]
    trial["counterweight"]["mass_kg"] = movable["mass_kg"] * 120 / envelope["counterweight_mm"][2]
    result = check_static_loads(envelope, trial)
    assert result["counterweight"]["ideal_arm_mm_for_nominal_x_balance"] == pytest.approx(105)
    assert result["ra"]["nominal_peak_gravity_torque_nm"] == pytest.approx(0)
    assert result["dec"]["nominal_peak_gravity_torque_nm"] == pytest.approx(0)
    assert result["ra"]["static_torque_upper_bound_nm"] > 0
    assert result["dec"]["static_torque_upper_bound_nm"] > 0
    assert result["ra"]["radial_weight_force_upper_n"] > 0
    assert result["ra"]["axial_weight_force_upper_n"] > 0
    assert result["dec"]["total_weight_force_upper_n"] > 0


@pytest.mark.parametrize("dec_offset", ([0, 0], [35, -27]))
def test_static_torque_bound_contains_mass_and_center_perturbations_and_cable_loads(dec_offset):
    envelope = json.loads(ENVELOPE.read_bytes())
    envelope["dec_axis_offset_yz_mm"] = dec_offset
    trial = json.loads(TRIAL.read_bytes())
    nominal = check_static_loads(envelope, trial)
    for sign in (-1, 1):
        disturbed = deepcopy(trial)
        moved = deepcopy(envelope)
        for body in disturbed["components"]:
            body["mass_kg"] += sign * body["mass_uncertainty_kg"]
            body["center_of_mass_mm"][1] += sign * body["center_uncertainty_mm"]
        ballast = disturbed["counterweight"]
        ballast["mass_kg"] += sign * ballast["mass_uncertainty_kg"]
        moved["counterweight_mm"][2] += sign * ballast["center_uncertainty_mm"]
        actual = check_static_loads(moved, disturbed)
        for axis in ("ra", "dec"):
            assert (
                actual[axis]["nominal_peak_gravity_torque_nm"] + trial["additional_axis_torque_bound_nm"][axis]
                <= nominal[axis]["static_torque_upper_bound_nm"]
            )


def test_reports_pinned_inputs_and_rejects_invalid_uncertainty():
    run = subprocess.run(
        [sys.executable, "-m", "mount.static_loads", str(ENVELOPE), str(TRIAL)],
        check=True, text=True, capture_output=True,
    )
    report = json.loads(run.stdout)
    assert report["input_provenance"] == "simulated"
    assert report["load_trial_sha256"] == sha256(TRIAL.read_bytes()).hexdigest()
    assert report["envelope_sha256"] == sha256(ENVELOPE.read_bytes()).hexdigest()
    trial = json.loads(TRIAL.read_bytes())
    trial["components"][0]["mass_uncertainty_kg"] = 1
    with pytest.raises(ValueError, match="mass uncertainty"):
        check_static_loads(json.loads(ENVELOPE.read_bytes()), trial)
