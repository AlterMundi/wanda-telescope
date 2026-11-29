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
from tests.test_mount_axis_calibration import trial as calibration_inputs
from tests.test_mount_holding_trial import simulated_hold
from tests.test_mount_homing_trial import stamp, trial_fixture
from tests.test_mount_slew_trace import pose_readback
from tests.test_mount_static_loads import TRIAL as LOAD_TRIAL
from tests.test_mount_travel_limits import ENVELOPE, TRIAL as STOP_TRIAL, timed_traces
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
