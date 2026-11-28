from hashlib import sha256
import json
import subprocess
import sys

import pytest

from mount.axis_calibration import calibrate
from mount.onstepx_config_check import comparison
from mount.slew_trace import screen_slew
from tests.test_mount_axis_calibration import angles_for, trial as calibration_inputs
from tests.test_mount_homing_trial import stamp
from tests.test_onstepx_configuration import controller_record
from utils.observation import manifest_bytes


def sample(time, ra, dec):
    return {"elapsed_s": time, "mechanical_deg": {"ra": ra, "dec": dec}}


@pytest.fixture
def trace(tmp_path, calibration_inputs):
    selection, travel = calibration_inputs
    selection["target"] = {"pier_side": "west", "instrument_deg": angles_for("west", 22, -18)}
    calibration = manifest_bytes(calibrate(tmp_path, selection, travel))
    trial = {
        "schema": "wanda.mount-slew-trial/v1", "provenance": "simulated", "assembly_id": selection["assembly_id"],
        "axis_report_sha256": sha256(calibration).hexdigest(),
        "angle_measurement": "Scripted independent axis readings",
        "speed_cap_source": "Scripted independent speed limits on both axes",
        "angle_uncertainty_deg": {"ra": 0.04, "dec": 0.04}, "time_uncertainty_s": 0.01,
        "speed_cap_deg_s": {"ra": 0.9, "dec": 0.75}, "pose_tolerance_deg": {"ra": 0.3, "dec": 0.3},
        "start_pier_side": "east", "finish": {"state": "settled", "pier_side": "west"},
        "samples": [sample(0, -12, 8), sample(14, -5, 4), sample(25, 0, 0), sample(49, 12, -9), sample(69, 22, -18)],
        "waypoints": [
            {"label": "avoid", "sample_index": 1, "mechanical_deg": {"ra": -5, "dec": 4}},
            {"label": "home", "sample_index": 2, "mechanical_deg": {"ra": 0, "dec": 0}},
        ],
    }
    return trial, travel, calibration


def keep(root, name, raw):
    path = root / name
    path.write_bytes(raw)
    return {"readback": name, "sha256": sha256(raw).hexdigest()}


def pose_readback(moment, side, ra, dec):
    angles = angles_for(side, ra, dec)
    return controller_record(at=stamp(moment), replies={
        b":GU#": b"nNpvET320#" if side == "east" else b"nNpvEW320#",
        b":GX42#": f'{angles["axis1"]:.6f}#'.encode(), b":GX43#": f'{angles["axis2"]:.6f}#'.encode(),
    })


@pytest.fixture
def bound_trace(tmp_path, trace, calibration_inputs):
    trial, travel, _ = trace
    selection, _ = calibration_inputs
    reference = controller_record(at=stamp(0))
    current = controller_record(at=stamp(15))
    raw_config = manifest_bytes(comparison({
        "schema": "wanda.onstepx-bench-selection/v1", "assembly_id": selection["assembly_id"],
        "provenance": "simulated", "travel_report_sha256": sha256(travel).hexdigest(),
        "reference_readback_sha256": sha256(reference).hexdigest(),
    }, travel, reference, current))
    config = keep(tmp_path, "configuration.json", raw_config)
    selection["configuration"] = {
        "report": config["readback"], "report_sha256": config["sha256"],
        "current_readback": keep(tmp_path, "current.json", current),
    }
    for index, sample_row in enumerate(selection["samples"]):
        side = "east" if sample_row["readback"].startswith("east") else "west"
        mechanical = sample_row["mechanical_deg"]
        sample_row.update(keep(tmp_path, sample_row["readback"], pose_readback(30 + index, side, **mechanical)))
    calibration = manifest_bytes(calibrate(tmp_path, selection, travel))
    trial["axis_report_sha256"] = sha256(calibration).hexdigest()
    trial["started_at_utc"] = stamp(60)
    trial["configuration_readbacks"] = {
        "before": keep(tmp_path, "before.json", pose_readback(50, "east", -12, 8)),
        "after": keep(tmp_path, "after.json", pose_readback(135, "west", 22, -18)),
    }
    return trial, travel, calibration, selection


def test_bound_slew_verifies_settings_and_both_independent_endpoints(tmp_path, bound_trace):
    trial, travel, calibration, _ = bound_trace
    result = screen_slew(trial, travel, calibration, root=tmp_path)
    bracket = result["configuration_bracket"]
    binding = json.loads(calibration)["configuration_binding"]
    assert result["slew_trial_pass"] and bracket["endpoints_match"]
    assert bracket["controller_configuration_sha256"] == binding["controller_configuration_sha256"]
    assert bracket["configuration_report_sha256"] == binding["configuration_report_sha256"]
    assert bracket["before_sha256"] == trial["configuration_readbacks"]["before"]["sha256"]
    assert bracket["endpoint_checks"]["before"]["error_bound_deg"] == pytest.approx({"ra": 0.19, "dec": 0.19})

    trial["configuration_readbacks"]["after"] = keep(tmp_path, "wrong-pose.json", pose_readback(135, "west", 25, -18))
    result = screen_slew(trial, travel, calibration, root=tmp_path)
    assert result["path_within_range"] and not result["slew_trial_pass"]
    assert not result["configuration_bracket"]["endpoint_checks"]["after"]["within_tolerance"]


def test_bound_calibration_rejects_a_setting_change_with_the_same_firmware(tmp_path, bound_trace):
    _, travel, _, selection = bound_trace
    item = selection["samples"][0]
    reading = json.loads((tmp_path / item["readback"]).read_bytes())
    reading["configuration"]["wire_readback"]["slew_current_us_per_step"] = "790.000"
    item.update(keep(tmp_path, item["readback"], manifest_bytes(reading)))
    with pytest.raises(ValueError, match="calibration readback differs"):
        calibrate(tmp_path, selection, travel)


def test_bound_slew_rejects_changed_settings_wrong_pier_side_and_unbracketed_time(tmp_path, bound_trace):
    trial, travel, calibration, _ = bound_trace
    overlapping = json.loads(pose_readback(135, "west", 22, -18))
    overlapping["read_started_at_utc"] = stamp(128)
    variants = [
        (controller_record(at=stamp(135), replies={b":GU#": b"nNpvEW320#", b":GX92#": b"790.000#"}), "differs from"),
        (pose_readback(135, "east", 22, -18), "recorded pier side"),
        (pose_readback(128, "west", 22, -18), "bracket the complete slew"),
        (manifest_bytes(overlapping), "bracket the complete slew"),
    ]
    for raw, message in variants:
        trial["configuration_readbacks"]["after"] = keep(tmp_path, "different.json", raw)
        with pytest.raises(ValueError, match=message):
            screen_slew(trial, travel, calibration, root=tmp_path)


def test_checks_each_interval_and_the_ordered_waypoints_of_a_simulated_flip(trace):
    result = screen_slew(*trace)

    assert result["input_provenance"] == "simulated"
    assert result["path_within_range"] and result["slew_trial_pass"]
    assert result["start_pier_side"] == "east"
    assert result["finish"]["expected_pier_side"] == "west"
    assert result["finish"]["error_bound_deg"] == pytest.approx({"ra": 0.19, "dec": 0.19})
    assert [waypoint["label"] for waypoint in result["waypoints"]] == ["avoid", "home"]
    assert all(waypoint["within_tolerance"] for waypoint in result["waypoints"])
    assert result["axes"]["ra"]["observed_path_bound_deg"] == pytest.approx([-14.849, 26.049])


def test_detects_possible_unseen_excursion_with_every_sample_inside_the_range(trace):
    trial, travel, calibration = trace
    trial["waypoints"] = []
    trial["samples"] = [sample(0, 88, 0), sample(16, 90, 0), sample(99.5, 22, -18)]
    result = screen_slew(trial, travel, calibration)

    axis = result["axes"]["ra"]
    assert axis["outside_or_unresolved_intervals"] == [0]
    assert not axis["samples_definitely_outside"]
    assert axis["observed_path_bound_deg"] == pytest.approx([18.376, 96.249])
    assert result["finish"]["within_tolerance"]
    assert not result["path_within_range"] and not result["slew_trial_pass"]


def test_flags_an_outside_sample_and_impossible_speed_change(trace):
    trace[0]["samples"][2] = sample(25, 94, 0)
    result = screen_slew(*trace)

    assert result["axes"]["ra"]["samples_definitely_outside"] == [2]
    assert result["axes"]["ra"]["inconsistent_intervals"] == [1, 2]
    assert result["axes"]["ra"]["observed_path_bound_deg"] is None
    assert not result["slew_trial_pass"]


@pytest.mark.parametrize("field, value", [("pier_side", "east"), ("pier_side", None), ("state", "aborted"), ("state", "fault")])
def test_path_with_good_angles_is_insufficient_for_aborted_or_wrong_side_slews(trace, field, value):
    trace[0]["finish"][field] = value
    result = screen_slew(*trace)

    assert result["path_within_range"] and result["finish"]["within_tolerance"]
    assert not result["slew_trial_pass"]


def test_requires_observed_motion_and_matches_each_selected_waypoint(trace):
    trial, _, _ = trace
    trial["waypoints"][1]["mechanical_deg"]["dec"] = 2
    result = screen_slew(*trace)
    assert result["path_within_range"] and result["motion_observed"]
    assert not result["waypoints"][1]["within_tolerance"] and not result["slew_trial_pass"]
    trial["waypoints"] = []
    trial["samples"] = [sample(0, 22, -18), sample(1, 22, -18)]
    result = screen_slew(*trace)
    assert result["path_within_range"] and result["finish"]["within_tolerance"]
    assert not result["motion_observed"] and not result["slew_trial_pass"]


def test_enforces_exact_sources_qualified_speed_and_monotonic_samples(trace):
    trial, travel, calibration = trace
    with pytest.raises(ValueError, match="matching calibration and travel"):
        screen_slew(trial, travel + b"\n", calibration)
    with pytest.raises(ValueError, match="matching calibration and travel"):
        screen_slew(trial, travel, calibration + b"\n")
    with pytest.raises(ValueError, match="matching calibration and travel"):
        screen_slew({**trial, "provenance": "measured"}, travel, calibration)
    with pytest.raises(ValueError, match="speed cap"):
        screen_slew({**trial, "speed_cap_deg_s": {"ra": 1.01, "dec": 0.75}}, travel, calibration)
    trial["samples"][2]["elapsed_s"] = 14.015
    with pytest.raises(ValueError, match="Timestamps"):
        screen_slew(*trace)


def test_cli_returns_failed_trial_exit_and_pins_trace(tmp_path, trace):
    trial, travel, calibration = trace
    trial["finish"]["state"] = "fault"
    raw = manifest_bytes(trial)
    paths = [tmp_path / name for name in ("trace.json", "travel.json", "calibration.json")]
    for path, contents in zip(paths, (raw, travel, calibration)):
        path.write_bytes(contents)
    run = subprocess.run(
        [sys.executable, "-m", "mount.slew_trace", *map(str, paths)], capture_output=True, text=True, timeout=10,
    )
    assert run.returncode == 2, run.stderr
    result = json.loads(run.stdout)
    assert result["trial_sha256"] == sha256(raw).hexdigest()
    assert result["finish"]["observed"]["state"] == "fault"
