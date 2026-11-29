from hashlib import sha256
import json
import subprocess
import sys

import pytest

from mount.axis_calibration import calibrate
from mount.bench_review import review_bench
from mount.holding_trial import holding_report
from mount.homing_trial import assess_homing
from mount.onstepx_config_check import comparison
from mount.static_loads import static_load_report
from mount.travel_limits import screen_limits
from tests.test_mount_axis_calibration import angles_for, trial as calibration_inputs
from tests.test_mount_holding_trial import simulated_hold
from tests.test_mount_homing_trial import stamp, trial_fixture
from tests.test_mount_slew_trace import keep, pose_readback, sample
from tests.test_mount_static_loads import TRIAL as LOAD_TRIAL
from tests.test_mount_travel_limits import ENVELOPE, TRIAL as STOP_TRIAL, timed_traces, watchdog_trial
from tests.test_onstepx_configuration import controller_record
from utils.observation import manifest_bytes


GEOMETRY = {**json.loads(ENVELOPE), "geometry_provenance": "simulated"}


def pin(root, selection, name, data):
    path = root / (name + ".json")
    path.write_bytes(data)
    selection["reports"][name] = {"path": path.name, "sha256": sha256(data).hexdigest()}


def assemble(root, calibration, clearance_results, *, stop_trial=STOP_TRIAL):
    geometry = manifest_bytes(GEOMETRY)
    clearance = manifest_bytes({**clearance_results, "envelope_sha256": sha256(geometry).hexdigest()})
    travel = manifest_bytes(screen_limits(geometry, clearance, manifest_bytes(stop_trial)))
    travel_digest = sha256(travel).hexdigest()
    loads = manifest_bytes(static_load_report(geometry, LOAD_TRIAL.read_bytes(), travel))
    holds = manifest_bytes(simulated_hold(travel, loads))
    holding = manifest_bytes(holding_report(holds, travel, loads))
    home_trial, _, _ = trial_fixture(root)
    baseline = (root / home_trial["configuration_readback"]["readback"]).read_bytes()
    reference = controller_record(at=stamp(0))
    configuration = manifest_bytes(comparison({
        "schema": "wanda.onstepx-bench-selection/v1", "provenance": "simulated", "assembly_id": STOP_TRIAL["assembly_id"],
        "travel_report_sha256": travel_digest, "reference_readback_sha256": sha256(reference).hexdigest(),
    }, travel, reference, baseline))
    configuration_digest = sha256(configuration).hexdigest()
    (root / "configuration.json").write_bytes(configuration)
    home_trial.update(travel_report_sha256=travel_digest, configuration_report_sha256=configuration_digest)
    homing = manifest_bytes(assess_homing(root, home_trial, travel, configuration))
    calibration.update(travel_report_sha256=travel_digest, configuration={
        "report": "configuration.json", "report_sha256": configuration_digest,
        "current_readback": home_trial["configuration_readback"],
    })
    for index, sample in enumerate(calibration["samples"]):
        side = sample["readback"].split("-", 1)[0]
        raw = pose_readback(40 + index, side, **sample["mechanical_deg"])
        (root / sample["readback"]).write_bytes(raw)
        sample["sha256"] = sha256(raw).hexdigest()
    fits = manifest_bytes(calibrate(root, calibration, travel))
    selection = {
        "schema": "wanda.mount-bench-review-selection/v1", "provenance": "simulated",
        "assembly_id": STOP_TRIAL["assembly_id"], "pier_sides": ["east", "west"],
        "operating_ranges_deg": {"ra": [-40, 40], "dec": [-30, 30]},
        "speed_cap_deg_s": {"ra": 0.8, "dec": 0.5}, "reports": {},
    }
    for name, data in (
        ("envelope", geometry), ("clearance", clearance), ("travel", travel), ("loads", loads),
        ("holding", holding), ("configuration", configuration), ("homing", homing), ("calibration", fits),
        ("baseline_readback", baseline), ("current_readback", controller_record(at=stamp(250))),
    ):
        pin(root, selection, name, data)
    return selection


@pytest.fixture
def selection(tmp_path, calibration_inputs):
    calibration, _ = calibration_inputs
    return assemble(tmp_path, calibration, {"geometry_provenance": "simulated", "continuous_clearance_pass": True})


def read_report(root, selection, item):
    return json.loads((root / selection["reports"][item]["path"]).read_bytes())


@pytest.fixture
def watchdog_selection(tmp_path, calibration_inputs, watchdog_trial):
    calibration, _ = calibration_inputs
    selection = assemble(tmp_path, calibration, {"geometry_provenance": "simulated", "continuous_clearance_pass": True},
                         stop_trial=timed_traces(watchdog_trial))
    travel = (tmp_path / "travel.json").read_bytes()
    entries = {}
    for event, moment, target in (("owner_stall", 221, "east"), ("host_power_loss", 231, "west")):
        axes = manifest_bytes(calibrate(tmp_path, {**calibration, "target": {
            "pier_side": target, "instrument_deg": angles_for(target, 22, -18),
        }}, travel))
        synthetic = {
            "schema": "wanda.mount-slew-trial/v1", "provenance": "simulated", "assembly_id": selection["assembly_id"],
            "axis_report_sha256": sha256(axes).hexdigest(), "started_at_utc": stamp(moment),
            "angle_measurement": "Scripted independent encoder positions", "speed_cap_source": "Scripted approach speed caps",
            "angle_uncertainty_deg": {"ra": 0.04, "dec": 0.04}, "time_uncertainty_s": 0.01,
            "speed_cap_deg_s": {"ra": 0.9, "dec": 0.75}, "pose_tolerance_deg": {"ra": 0.3, "dec": 0.3},
            "start_pier_side": "east", "finish": {"state": "fault", "pier_side": "east"},
            "samples": [sample(0, 20.3, 8), sample(0.5, 20.65, 7.7), sample(1.0, 20.95, 7.6), sample(1.55, 21.4, 7.5)],
            "configuration_readbacks": {
                "before": keep(tmp_path, f"{event}-before.json", pose_readback(moment - 2, "east", 20.3, 8)),
                "after": keep(tmp_path, f"{event}-after.json", pose_readback(moment + 3, "east", 21.4, 7.5)),
            },
            "interruption": {
                "event": event, "trigger_sample_index": 1, "rest_verified": True,
                "speed_cap_deg_s": {"ra": 1.1, "dec": 0.9}, "speed_cap_source": "Scripted fault-to-rest speed cap",
                "trigger_speed": {"measurement": "Scripted shaft speed at the fault marker", "deg_s": {"ra": 0.87, "dec": -0.68},
                                  "uncertainty_deg_s": {"ra": 0.02, "dec": 0.02}},
                "watchdog_inhibit": {"elapsed_s": 1.03, "time_uncertainty_s": 0.02, "verified": True,
                                     "measurement": "Scripted independent drive inhibit"},
            },
        }
        entries[event] = {}
        for key, raw in (("trial", manifest_bytes(synthetic)), ("calibration", axes)):
            kept = keep(tmp_path, f"{event}-{key}.json", raw)
            entries[event][key] = {"path": kept["readback"], "sha256": kept["sha256"]}
    selection["watchdog_slews"] = entries
    return selection


def test_review_replays_both_watchdog_faults_against_the_selected_window(tmp_path, watchdog_selection):
    review = review_bench(tmp_path, watchdog_selection)

    assert review["bench_review_pass"] and review["checks"]["two_axis_watchdog_stops"]
    assert set(review["watchdog_slews"]) == {"owner_stall", "host_power_loss"}
    for event, result in review["watchdog_slews"].items():
        assert result["trial_sha256"] == watchdog_selection["watchdog_slews"][event]["trial"]["sha256"]
        assert result["covers_requested_speeds"] and result["uses_selected_pier_sides"]
        assert result["interruption"]["watchdog_inhibit"]["seconds_to_inhibit_upper_s"] == pytest.approx(0.56)


@pytest.mark.parametrize("failure", ("late_cut", "slow_trigger"))
def test_review_refuses_watchdog_stops_that_miss_either_fault_gate(tmp_path, watchdog_selection, failure):
    entry = watchdog_selection["watchdog_slews"]["host_power_loss"]["trial"]
    path = tmp_path / entry["path"]
    raw = json.loads(path.read_bytes())
    if failure == "late_cut":
        raw["interruption"]["watchdog_inhibit"]["elapsed_s"] = 1.36
    else:
        raw["interruption"]["trigger_speed"]["deg_s"]["dec"] = -0.40
    path.write_bytes(manifest_bytes(raw))
    entry["sha256"] = sha256(path.read_bytes()).hexdigest()

    review = review_bench(tmp_path, watchdog_selection)

    assert not review["bench_review_pass"] and not review["checks"]["two_axis_watchdog_stops"]
    failed = review["watchdog_slews"]["host_power_loss"]
    assert not (failed["interruption"]["stop_trial_pass"] if failure == "late_cut" else failed["covers_requested_speeds"])


@pytest.mark.parametrize("failure", ("calibration", "early_readback", "overlapping_motion"))
def test_review_rejects_watchdog_trials_outside_its_calibration_or_timeline(tmp_path, watchdog_selection, failure):
    if failure == "early_readback":
        pin(tmp_path, watchdog_selection, "current_readback", controller_record(at=stamp(226)))
        reason = "final stationary readback after the selected host_power_loss"
    elif failure == "overlapping_motion":
        ref = watchdog_selection["watchdog_slews"]["host_power_loss"]["trial"]
        path = tmp_path / ref["path"]
        trial = json.loads(path.read_bytes())
        trial["started_at_utc"] = stamp(222)
        trial["configuration_readbacks"]["before"] = keep(tmp_path, "earlier.json", pose_readback(220, "east", 20.3, 8))
        path.write_bytes(manifest_bytes(trial))
        ref["sha256"] = sha256(path.read_bytes()).hexdigest()
        reason = "separate slews with disjoint motion intervals"
    else:
        ref = watchdog_selection["watchdog_slews"]["owner_stall"]["calibration"]
        path = tmp_path / ref["path"]
        report = json.loads(path.read_bytes())
        report["measurement_uncertainty_deg"]["ra"] += 0.01
        path.write_bytes(manifest_bytes(report))
        ref["sha256"] = sha256(path.read_bytes()).hexdigest()
        reason = "owner_stall target must use the selected calibration"

    with pytest.raises(ValueError, match=reason):
        review_bench(tmp_path, watchdog_selection)


def test_bench_review_pins_one_continuous_candidate_and_controller_readback(tmp_path, selection):
    path = tmp_path / "review.json"
    path.write_bytes(manifest_bytes(selection))
    run = subprocess.run([sys.executable, "-m", "mount.bench_review", str(path)],
                         capture_output=True, text=True, timeout=10)
    assert run.returncode == 0, run.stderr
    review = json.loads(run.stdout)
    assert review["reports_sha256"] == {name: item["sha256"] for name, item in selection["reports"].items()}
    assert review["selection_sha256"] == sha256(path.read_bytes()).hexdigest()
    assert review["bench_review_pass"] and review["input_provenance"] == "simulated"
    assert review["axes"]["ra"]["calibrated_by_pier_side_deg"]["west"] == pytest.approx([-54.85, 44.85])
    assert review["axes"]["dec"]["calibrated_by_pier_side_deg"]["east"] == pytest.approx([-34.85, 34.85])


def test_bench_review_retains_timed_stop_evidence_for_the_selected_geometry(tmp_path, calibration_inputs):
    calibration, _ = calibration_inputs
    stop = timed_traces(STOP_TRIAL)
    selection = assemble(tmp_path, calibration, {"geometry_provenance": "simulated", "continuous_clearance_pass": True},
                         stop_trial=stop)

    review = review_bench(tmp_path, selection)

    assert review["bench_review_pass"]
    assert review["stop_trace_bounds"] == stop["trace_bounds"]
    assert review["axes"]["ra"]["stop_screen_deg"][1] == pytest.approx(92.15)


@pytest.mark.parametrize("fault", ["outside_fit", "speed", "different_setup", "missing_side", "holding", "homing"])
def test_bench_review_pass_requires_every_selected_gate(tmp_path, selection, fault):
    if fault == "outside_fit":
        selection["operating_ranges_deg"]["ra"][-1] = 45
        check = "requested_ranges_fit"
    elif fault == "speed":
        selection["speed_cap_deg_s"]["ra"] = 100
        check = "requested_speeds_fit"
    elif fault == "different_setup":
        pin(tmp_path, selection, "current_readback", controller_record(at=stamp(250), replies={b":GXEw#": b"95#"}))
        check = "controller_configuration_matches"
    elif fault == "missing_side":
        calibration = read_report(tmp_path, selection, "calibration")
        del calibration["models"]["west"]
        pin(tmp_path, selection, "calibration", manifest_bytes(calibration))
        check = "requested_ranges_fit"
    else:
        report = read_report(tmp_path, selection, fault)
        report["homing_pass" if fault == "homing" else "holding_trial_pass"] = False
        pin(tmp_path, selection, fault, manifest_bytes(report))
        check = "homing_and_power_recovery" if fault == "homing" else "holding"
    result = review_bench(tmp_path, selection)
    assert not result["bench_review_pass"] and result["checks"][check] is False
    if fault == "different_setup":
        assert result["changed_controller_settings"] == {"configuration.axis1_max_deg": {"bench": "93", "current": "95"}}


def test_refuses_stale_readback_and_substituted_reports(tmp_path, selection):
    pin(tmp_path, selection, "current_readback", controller_record(at=stamp(180)))
    with pytest.raises(ValueError, match="after the last home trial"):
        review_bench(tmp_path, selection)
    pin(tmp_path, selection, "current_readback", controller_record(at=stamp(250)))
    loads = read_report(tmp_path, selection, "loads")
    pin(tmp_path, selection, "loads", manifest_bytes({**loads, "load_trial_sha256": "1" * 64}))
    with pytest.raises(ValueError, match="holding report does not pin the selected inputs"):
        review_bench(tmp_path, selection)


def test_rejects_mixed_provenance_and_tampered_bytes(tmp_path, selection):
    with pytest.raises(ValueError, match="selected assembly and provenance"):
        review_bench(tmp_path, {**selection, "provenance": "measured"})
    report = tmp_path / selection["reports"]["homing"]["path"]
    report.write_bytes(report.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="does not match its selected SHA-256"):
        review_bench(tmp_path, selection)
