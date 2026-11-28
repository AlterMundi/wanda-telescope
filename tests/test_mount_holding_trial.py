from hashlib import sha256
import json
import math

import pytest

from mount.holding_trial import AXES, holding_report
from mount.static_loads import static_load_report
from tests.test_mount_static_loads import TRIAL as LOAD_TRIAL
from tests.test_mount_travel_limits import ENVELOPE, TRIAL as STOP_TRIAL, assess


def encode(item):
    return json.dumps(item).encode()


def simulated_hold(travel_bytes, load_bytes):
    travel, loads = map(json.loads, (travel_bytes, load_bytes))
    trial = {
        "schema": "wanda.mount-holding-trial/v1", "provenance": "simulated",
        "assembly_id": travel["assembly_id"], "travel_report_sha256": sha256(travel_bytes).hexdigest(),
        "static_load_report_sha256": sha256(load_bytes).hexdigest(), "proof_multiplier": 1.2,
        "holding_configuration": "Simulated powered RA and DEC hold on a restrained bench",
        "angle_measurement": "Generated stationary scale readings",
        "torque_measurement": "Generated net axis torque, including gravity", "axes": {},
    }
    for axis in AXES:
        target = loads[axis]
        pose = {}
        for name in AXES:
            lower, upper = travel["candidate_ranges_deg"][f"{name}_range_deg"]
            pose[name] = min(max(lower + 0.1, target["nominal_peak_pose_deg"][name]), upper - 0.1)
        torque = math.copysign(1.2 * target["static_torque_upper_bound_nm"] + 0.05,
                               target["nominal_peak_gravity_torque_signed_nm"])
        trial["axes"][axis] = {
            "before_deg": pose, "angle_uncertainty_deg": 0.002, "torque_uncertainty_nm": 0.01,
            "peak_pose_tolerance_deg": 0.15, "minimum_dwell_s": 20, "max_sample_gap_s": 11,
            "max_creep_deg": 0.015, "max_deflection_deg": 0.05, "max_residual_deg": 0.02,
            "released_deg": {**pose, axis: pose[axis] + 0.002},
            "powered_hold_unassisted_verified": True, "release_settled_verified": True,
            "dwell": [
                {"elapsed_s": time, "net_torque_nm": torque, "pose_deg": {**pose, axis: pose[axis] + delta}}
                for time, delta in [(0, 0.01), (10, 0.013), (20, 0.014)]
            ],
        }
    return trial


@pytest.fixture
def selected():
    travel = encode(assess(STOP_TRIAL))
    loads = encode(static_load_report(ENVELOPE, LOAD_TRIAL.read_bytes(), travel))
    return simulated_hold(travel, loads), travel, loads


def test_screen_binds_exact_travel_and_preserves_peak_direction(selected):
    _, travel, raw = selected
    loads, bounds = json.loads(raw), json.loads(travel)["candidate_ranges_deg"]
    for axis in AXES:
        assert loads[f"{axis}_range_deg"] == bounds[f"{axis}_range_deg"]
        assert abs(loads[axis]["nominal_peak_gravity_torque_signed_nm"]) == loads[axis]["nominal_peak_gravity_torque_nm"]
    assert loads["travel_report_sha256"] == sha256(travel).hexdigest()
    with pytest.raises(ValueError, match="exact geometry"):
        static_load_report(ENVELOPE + b"\n", LOAD_TRIAL.read_bytes(), travel)
    changed = json.loads(travel)
    changed["candidate_ranges_deg"]["ra_range_deg"][0] = -170
    with pytest.raises(ValueError, match="inside the geometry ranges"):
        static_load_report(ENVELOPE, LOAD_TRIAL.read_bytes(), encode(changed))


def test_both_axes_hold_with_conservative_bounds(selected):
    trial, travel, loads = selected
    raw = encode(trial)
    result = holding_report(raw, travel, loads)
    assert result["holding_trial_pass"]
    assert result["input_provenance"] == "simulated"
    assert result["holding_trial_sha256"] == sha256(raw).hexdigest()
    for axis in result["axes"].values():
        assert axis["holding_margin_lower_nm"] == pytest.approx(0.04)
        assert axis["deflection_upper_deg"] == pytest.approx(0.018)
        assert axis["creep_upper_deg"] == pytest.approx(0.008)
        assert axis["residual_upper_deg"] == pytest.approx(0.006)


def test_late_slip_wrong_direction_and_unsustained_load_fail(selected):
    trial, travel, loads = selected
    ra, dec = (trial["axes"][axis] for axis in AXES)
    ra["dwell"][-1]["pose_deg"]["ra"] += 0.08
    ra["released_deg"]["ra"] += 0.03
    dec["dwell"] = dec["dwell"][::2]
    dec["dwell"][-1]["net_torque_nm"] *= -1
    dec["minimum_dwell_s"] = 30
    result = holding_report(encode(trial), travel, loads)
    assert not result["holding_trial_pass"]
    ra_checks = result["axes"]["ra"]["checks"]
    assert ra_checks["proof_load"]
    assert not any(ra_checks[key] for key in ("deflection", "creep", "residual"))
    dec_checks = result["axes"]["dec"]["checks"]
    assert not any(dec_checks[key] for key in ("proof_load", "dwell_duration", "sample_spacing"))


def test_scope_provenance_and_approved_load_path_are_enforced(selected):
    trial, travel, loads = selected
    with pytest.raises(ValueError, match="exact travel"):
        holding_report(encode(trial), travel + b"\n", loads)
    with pytest.raises(ValueError, match="same assembly and provenance"):
        holding_report(encode({**trial, "provenance": "measured"}), travel, loads)
    trial["axes"]["ra"]["powered_hold_unassisted_verified"] = False
    trial["axes"]["dec"]["released_deg"]["ra"] = json.loads(travel)["candidate_ranges_deg"]["ra_range_deg"][1]
    result = holding_report(encode(trial), travel, loads)
    assert not result["holding_trial_pass"]
    assert not result["axes"]["ra"]["checks"]["powered_hold_on_selected_load_path"]
    assert not result["axes"]["dec"]["checks"]["poses_inside_travel"]
