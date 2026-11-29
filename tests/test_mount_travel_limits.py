from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path

import pytest

from mount.equatorial_bench import AxisPose, EquatorialBench, MotionRefused
from mount.travel_limits import screen_limits


MOUNT = Path(__file__).resolve().parents[1] / "mount"
ENVELOPE = (MOUNT / "envelope-example.json").read_bytes()
TRIAL = json.loads((MOUNT / "stop-trial-example.json").read_bytes())


def assess(trial, *, continuous_clearance=True, geometry=ENVELOPE):
    clearance = json.dumps({
        "envelope_sha256": sha256(geometry).hexdigest(),
        "geometry_provenance": json.loads(geometry).get("geometry_provenance", "unspecified"),
        "continuous_clearance_pass": continuous_clearance,
    }).encode()
    return screen_limits(geometry, clearance, json.dumps(trial).encode())


def test_stop_peak_and_uncertainty_reduce_both_sides_of_the_travel_range():
    report = assess(TRIAL)
    assert report["input_provenance"] == "simulated"
    bounds = report["candidate_ranges_deg"]
    assert bounds["ra_range_deg"] == pytest.approx([-91.9, 93.7])
    assert bounds["dec_range_deg"] == pytest.approx([-83.8, 84.0])
    right = report["axes"]["ra"]["positive"]
    assert right["switch_stop_upper_along_deg"] == pytest.approx(96.9)
    assert right["events"]["power_cut"]["max_excursion_bound_deg"] == pytest.approx(1.4)
    assert right["events"]["power_cut"]["observed_peak_upper_deg"] == pytest.approx(92.3)

    bench = EquatorialBench(**bounds, slew_deg_s=1.0, ra_tracking_sign=1)
    bench.confirm_local_home()
    with pytest.raises(MotionRefused, match="outside"):
        bench.slew_to(AxisPose(94, 0))
    bench.slew_to(AxisPose(93, -80))


def test_late_limit_and_reverse_measurements_block_the_rectangle():
    trial = deepcopy(TRIAL)
    right = trial["axes"]["ra"]["positive"]["trials"]
    right["limit_switch"][0]["positions_deg"] = [98.6, 99.0, 98.9]
    right["power_cut"][0]["positions_deg"] = [91, -99.5, 91.3]
    report = assess(trial)
    findings = report["axes"]["ra"]["positive"]["findings"]
    assert any("combined trigger and stop" in finding for finding in findings)
    assert any("reverse excursion" in finding for finding in findings)
    assert report["candidate_ranges_deg"] is None


def test_refuses_uncovered_speed_or_missing_recovery_verification():
    trial = deepcopy(TRIAL)
    side = trial["axes"]["dec"]["negative"]
    side["trials"]["command_stop"][0]["approach_speed_deg_s"] = 0.8
    side["recovery"]["requires_local_ack"] = False
    side["trials"]["power_cut"][0]["rest_verified"] = False
    report = assess(trial)
    assert report["candidate_ranges_deg"] is None
    assert report["axes"]["dec"]["negative"]["findings"] == [
        "requires_local_ack", "command_stop: approach speed did not cover the requested operating rate",
        "power_cut: rest was not verified",
    ]


def test_no_candidate_from_a_failed_or_mismatched_clearance_sweep():
    assert assess(TRIAL, continuous_clearance=False)["candidate_ranges_deg"] is None
    clearance = json.dumps({"envelope_sha256": "0" * 64, "continuous_clearance_pass": True}).encode()
    with pytest.raises(ValueError, match="exact geometry revision"):
        screen_limits(ENVELOPE, clearance, b"{}")
    with pytest.raises(ValueError, match="measured geometry"):
        assess({**TRIAL, "provenance": "measured"})


def test_travel_screen_requires_the_allowances_from_the_selected_geometry():
    allowances = {"head": 2, "base": 0, "pier": 1, "counterweight": 1}
    geometry = json.dumps({**json.loads(ENVELOPE), "geometry_uncertainty_mm": allowances}).encode()
    clearance = {"envelope_sha256": sha256(geometry).hexdigest(), "continuous_clearance_pass": True}
    trial = json.dumps(TRIAL).encode()
    with pytest.raises(ValueError, match="selected geometry uncertainty"):
        screen_limits(geometry, json.dumps(clearance).encode(), trial)
    clearance["geometry_uncertainty_mm"] = allowances
    assert screen_limits(geometry, json.dumps(clearance).encode(), trial)["candidate_ranges_deg"] is not None
