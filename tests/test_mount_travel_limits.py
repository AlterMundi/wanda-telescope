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


def test_travel_screen_requires_clearance_from_the_selected_declination_axis():
    offset = [20, -6]
    geometry = json.dumps({**json.loads(ENVELOPE), "dec_axis_offset_yz_mm": offset}).encode()
    clearance = {"envelope_sha256": sha256(geometry).hexdigest(), "continuous_clearance_pass": True}
    trial = json.dumps(TRIAL).encode()
    with pytest.raises(ValueError, match="selected DEC axis offset"):
        screen_limits(geometry, json.dumps(clearance).encode(), trial)
    clearance["dec_axis_offset_yz_mm"] = offset
    report = screen_limits(geometry, json.dumps(clearance).encode(), trial)
    assert report["dec_axis_offset_yz_mm"] == offset and report["candidate_ranges_deg"] is not None


@pytest.fixture
def watchdog_trial():
    trial = deepcopy(TRIAL)
    trial["watchdog"] = {
        "timing_measurement": "Scripted observations on an independent bench clock",
        "timing_uncertainty_s": 0.03, "max_inhibit_delay_s": 0.9, "max_rest_delay_s": 1.6,
    }
    for axis in trial["axes"].values():
        for side, sign in (("negative", -1), ("positive", 1)):
            traces = axis[side]["trials"]
            standard = traces["power_cut"][0]
            start = standard["positions_deg"][0]
            for event, excursion, delay in (("owner_stall", 1.8, 0.65), ("host_power_loss", 2.3, 0.8)):
                traces[event] = [{
                    **standard, "positions_deg": [start, start + sign * 0.7, start + sign * excursion, start + sign * 1.5],
                    "seconds_to_inhibit": delay, "seconds_to_rest": 1.5, "independent_inhibit_verified": True,
                }]
    return trial


def test_watchdog_fault_to_rest_travel_reduces_the_existing_candidate_rectangle(watchdog_trial):
    initial = assess(TRIAL)
    assert "watchdog" not in initial
    report = assess(watchdog_trial)
    assert report["input_provenance"] == "simulated" and report["watchdog"]["screen_pass"]
    events = report["axes"]["ra"]["positive"]["events"]
    assert events["host_power_loss"]["max_fault_to_inhibit_upper_s"] == pytest.approx(0.83)
    assert events["host_power_loss"]["max_fault_to_rest_upper_s"] == pytest.approx(1.53)
    assert events["host_power_loss"]["max_excursion_bound_deg"] == pytest.approx(2.5)
    assert events["host_power_loss"]["max_excursion_bound_deg"] > events["power_cut"]["max_excursion_bound_deg"]
    assert report["candidate_ranges_deg"]["ra_range_deg"] == pytest.approx([-90.6, 92.6])
    assert report["candidate_ranges_deg"]["dec_range_deg"] == pytest.approx([-82.3, 82.8])


@pytest.mark.parametrize(("change", "finding"), [
    ({"seconds_to_inhibit": None, "independent_inhibit_verified": False}, "independent inhibit was not verified"),
    ({"seconds_to_inhibit": 0.88}, "fault-to-inhibit time exceeded the selected bound"),
    ({"seconds_to_rest": 1.58}, "fault-to-rest time exceeded the selected bound"),
    ({"positions_deg": [-82, -91, -89]}, "observed excursion exceeded the available reserve"),
    ({"rest_verified": False}, "rest was not verified"),
])
def test_watchdog_failure_precludes_a_candidate(watchdog_trial, change, finding):
    trace = watchdog_trial["axes"]["dec"]["negative"]["trials"]["host_power_loss"][0]
    trace.update(change)
    report = assess(watchdog_trial)
    assert not report["watchdog"]["screen_pass"] and report["candidate_ranges_deg"] is None
    assert "host_power_loss: " + finding in report["axes"]["dec"]["negative"]["findings"]


def test_watchdog_faults_need_both_directions_and_ordered_timing(watchdog_trial):
    traces = watchdog_trial["axes"]["ra"]["negative"]["trials"]
    missing = traces.pop("owner_stall")
    with pytest.raises(ValueError, match="both axes and directions"):
        assess(watchdog_trial)
    traces["owner_stall"] = missing
    missing[0]["seconds_to_inhibit"] = 2
    with pytest.raises(ValueError, match="within the retained fault-to-rest trace"):
        assess(watchdog_trial)
