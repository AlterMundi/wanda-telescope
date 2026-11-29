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
from tests.test_mount_travel_limits import assess, timed_traces, watchdog_trial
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


def interrupted_trace(trace):
    trial, travel, calibration = trace
    trial["samples"] = [sample(0, 93.0, 8), sample(0.5, 93.4, 7.7), sample(1.05, 93.9, 7.6)]
    trial["waypoints"] = []
    trial["finish"] = {"state": "aborted", "pier_side": "east"}
    trial["interruption"] = {
        "event": "command_stop", "trigger_sample_index": 1, "rest_verified": True,
        "speed_cap_deg_s": {"ra": 1.1, "dec": 0.9}, "speed_cap_source": "Scripted independent fault-to-rest bound",
    }
    return trial, travel, calibration


def test_interrupted_slew_checks_approach_and_physical_stop_reserve_without_qualifying_goto(trace, tmp_path):
    trial, travel, calibration = interrupted_trace(trace)
    report = screen_slew(trial, travel, calibration)

    assert not report["slew_trial_pass"] and not report["path_within_range"]
    stopped = report["interruption"]
    assert stopped["stop_trial_pass"] and all(stopped["checks"].values())
    assert stopped["seconds_to_rest_upper_s"] == pytest.approx(0.57)
    ra = stopped["axes"]["ra"]
    assert ra["stop_path_bound_deg"][1] > report["axes"]["ra"]["candidate_range_deg"][1]
    assert ra["stop_path_bound_deg"][1] < ra["stop_limits_deg"][1]
    assert ra["stop_excursion_upper_deg"] == pytest.approx(0.6435)
    paths = [tmp_path / name for name in ("stop.json", "travel.json", "calibration.json")]
    for path, contents in zip(paths, (manifest_bytes(trial), travel, calibration), strict=True):
        path.write_bytes(contents)
    process = subprocess.run([sys.executable, "-m", "mount.slew_trace", *map(str, paths)],
                             capture_output=True, text=True, timeout=10)
    assert process.returncode == 0, process.stderr
    assert json.loads(process.stdout)["interruption"] == stopped


@pytest.mark.parametrize("failure", ("outside", "stopped_axis", "late", "unchecked_rest"))
def test_interrupted_slew_refuses_an_unqualified_stop(trace, failure):
    trial, travel, calibration = interrupted_trace(trace)
    if failure == "outside":
        trial["samples"][-1] = sample(1.4, 99.8, 7.6)
        trial["interruption"]["speed_cap_deg_s"]["ra"] = 9
        flag = "stop_within_reserved_geometry"
    elif failure == "stopped_axis":
        trial["samples"][0]["mechanical_deg"]["dec"] = 7.7
        flag = "motion_seen_before_trigger"
    elif failure == "late":
        trial["samples"][-1]["elapsed_s"] = 1.6
        trial["interruption"]["event"] = "power_cut"
        flag = "rest_within_bench_bound"
    else:
        trial["interruption"]["rest_verified"] = False
        flag = None

    stopped = screen_slew(trial, travel, calibration)["interruption"]

    assert not stopped["stop_trial_pass"]
    if flag is None:
        assert not stopped["rest_verified"]
    else:
        assert not stopped["checks"][flag]


@pytest.fixture
def watchdog_slew(tmp_path, trace, calibration_inputs, watchdog_trial):
    trial, _, _ = interrupted_trace(trace)
    travel = manifest_bytes(assess(timed_traces(watchdog_trial)))
    selection, _ = calibration_inputs
    selection.update(travel_report_sha256=sha256(travel).hexdigest(),
                     target={"pier_side": "west", "instrument_deg": angles_for("west", 22, -18)})
    axes = manifest_bytes(calibrate(tmp_path, selection, travel))
    trial["axis_report_sha256"] = sha256(axes).hexdigest()
    trial["finish"]["state"] = "fault"
    trial["samples"] = [sample(0, 90.3, 8.0), sample(0.5, 90.65, 7.7), sample(1.0, 90.95, 7.6), sample(1.55, 91.4, 7.5)]
    trial["interruption"].update(event="host_power_loss", watchdog_inhibit={
        "elapsed_s": 1.03, "time_uncertainty_s": 0.02, "verified": True,
        "measurement": "Scripted independent drive enable monitor sharing the encoder clock",
    })
    return trial, travel, axes


@pytest.mark.parametrize(("event", "inhibit_bound"), (("owner_stall", 0.68), ("host_power_loss", 0.83)))
def test_watchdog_interruption_checks_independent_inhibit_and_rest_on_both_axes(watchdog_slew, event, inhibit_bound):
    trial, travel, axes = watchdog_slew
    trial["interruption"]["event"] = event
    result = screen_slew(trial, travel, axes)

    stopped = result["interruption"]
    assert stopped["stop_trial_pass"] and not result["slew_trial_pass"]
    assert stopped["watchdog_inhibit"]["seconds_to_inhibit_upper_s"] == pytest.approx(0.56)
    assert stopped["seconds_to_rest_upper_s"] == pytest.approx(1.07)
    assert stopped["checks"]["inhibit_order_verified"]
    for bounds in stopped["axes"].values():
        assert bounds["bench_inhibit_bound_s"] == pytest.approx(inhibit_bound)
        assert bounds["bench_rest_bound_s"] == pytest.approx(1.53)


@pytest.mark.parametrize(("change", "check"), [
    ({"elapsed_s": None, "verified": False}, "independent_inhibit_verified"),
    ({"elapsed_s": 1.36}, "inhibit_within_bench_bound"),
    ({"elapsed_s": 0.51}, "inhibit_order_verified"),
])
def test_a_stopped_mount_alone_cannot_verify_the_watchdog(watchdog_slew, change, check):
    trial, travel, axes = watchdog_slew
    trial["interruption"]["watchdog_inhibit"].update(change)

    stopped = screen_slew(trial, travel, axes)["interruption"]

    assert stopped["rest_verified"] and stopped["checks"]["stop_within_reserved_geometry"]
    assert stopped["checks"]["rest_within_bench_bound"]
    assert not stopped["checks"][check] and not stopped["stop_trial_pass"]


def test_watchdog_interruption_needs_passing_pinned_watchdog_travel(watchdog_slew):
    trial, travel, axes = watchdog_slew
    travel_report = json.loads(travel)
    travel_report["watchdog"]["screen_pass"] = False
    changed = manifest_bytes(travel_report)
    axes = manifest_bytes({**json.loads(axes), "travel_report_sha256": sha256(changed).hexdigest()})
    trial["axis_report_sha256"] = sha256(axes).hexdigest()

    with pytest.raises(ValueError, match="passing watchdog travel evidence"):
        screen_slew(trial, changed, axes)


def test_watchdog_interruption_honors_the_stricter_axis_and_direction(watchdog_slew):
    trial, travel, axes = watchdog_slew
    report = json.loads(travel)
    event = report["axes"]["dec"]["negative"]["events"]["host_power_loss"]
    event["max_fault_to_inhibit_upper_s"] = 0.50
    changed = manifest_bytes(report)
    axes = manifest_bytes({**json.loads(axes), "travel_report_sha256": sha256(changed).hexdigest()})
    trial["axis_report_sha256"] = sha256(axes).hexdigest()

    stopped = screen_slew(trial, changed, axes)["interruption"]

    assert stopped["axes"]["ra"]["inhibit_within_bench_bound"]
    assert stopped["axes"]["dec"]["bench_inhibit_bound_s"] == 0.50
    assert not stopped["axes"]["dec"]["inhibit_within_bench_bound"] and not stopped["stop_trial_pass"]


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
