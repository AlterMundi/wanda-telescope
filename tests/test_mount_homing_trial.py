from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import subprocess
import sys

import pytest

from mount.homing_trial import assess_homing
from mount.onstepx_config_check import comparison
from tests.test_mount_travel_limits import TRIAL, assess
from tests.test_onstepx_configuration import controller_record
from utils.observation import manifest_bytes


EPOCH = datetime(2025, 12, 1, 3, 0, tzinfo=timezone.utc)


def stamp(seconds):
    return (EPOCH + timedelta(seconds=seconds)).isoformat()


def trial_fixture(directory):
    travel = manifest_bytes(assess(TRIAL))
    reference = controller_record(at=stamp(0))
    current = controller_record(at=stamp(15))
    bench = {
        "schema": "wanda.onstepx-bench-selection/v1", "assembly_id": TRIAL["assembly_id"],
        "provenance": "simulated", "travel_report_sha256": sha256(travel).hexdigest(),
        "reference_readback_sha256": sha256(reference).hexdigest(),
    }
    configuration = manifest_bytes(comparison(bench, travel, reference, current))

    def record(name, contents, mechanical=None):
        file = directory / (name + ".json")
        file.write_bytes(contents)
        item = {"readback": file.name, "sha256": sha256(contents).hexdigest()}
        return item if mechanical is None else {**item, "mechanical_deg": dict(zip(("ra", "dec"), mechanical))}

    trial = {
        "schema": "wanda.mount-homing-trial/v1", "provenance": "simulated", "assembly_id": TRIAL["assembly_id"],
        "travel_report_sha256": sha256(travel).hexdigest(), "configuration_report_sha256": sha256(configuration).hexdigest(),
        "configuration_readback": record("controller", current), "angle_measurement": "simulated independent angle reference",
        "tolerance_deg": {"ra": 0.1, "dec": 0.1}, "uncertainty_deg": {"ra": 0.01, "dec": 0.01},
        "cycles": [],
    }
    for index in range(10):
        begin = 20 * (index + 1)
        settled = controller_record(at=stamp(begin + 17), replies={
            b":GU#": b"nNpHvEo320#", b":GX42#": b"0.000000#", b":GX43#": b"0.000000#",
        })
        cycle_id = f"cycle-{index + 1}"
        start_angles = (8 + index * 2 * (1 if index < 5 else -1), -11 + index * 3)
        cycle = {
            "id": cycle_id,
            "start": record(cycle_id + "-start", controller_record(at=stamp(begin)), start_angles),
            "settled": record(cycle_id + "-settled", settled, (-0.015 + index * 0.004, 0.02 - index * 0.003)),
            "local_home_started_at_utc": stamp(begin + 10),
        }
        if index == 9:
            cycle["power_cycle"] = {
                "off_at_utc": stamp(begin + 2), "restored_at_utc": stamp(begin + 6),
                "restored_without_motion": True, "evidence": "simulated power and axis log",
            }
        trial["cycles"].append(cycle)
    return trial, travel, configuration


def replace_readback(directory, item, **changes):
    path = directory / item["readback"]
    changed = manifest_bytes({**json.loads(path.read_bytes()), **changes})
    path.write_bytes(changed)
    item["sha256"] = sha256(changed).hexdigest()


def test_cli_pins_repeatable_homing_evidence_and_uncertainty(tmp_path):
    trial, travel, configuration = trial_fixture(tmp_path)
    raw = manifest_bytes(trial)
    paths = [tmp_path / f"{name}.json" for name in ("trial", "travel", "configuration")]
    for path, contents in zip(paths, (raw, travel, configuration)):
        path.write_bytes(contents)
    run = subprocess.run([sys.executable, "-m", "mount.homing_trial", *map(str, paths)],
                         capture_output=True, text=True, timeout=10)
    assert run.returncode == 0, run.stderr
    report = json.loads(run.stdout)
    assert report["input_provenance"] == "simulated"
    assert report["trial_sha256"] == sha256(raw).hexdigest()
    assert report["configuration_readback_sha256"] == trial["configuration_readback"]["sha256"]
    assert report["homing_pass"] and report["cycle_count"] == 10
    assert report["axes"]["ra"]["repeatability_upper_deg"] == pytest.approx(0.056)
    assert report["axes"]["dec"]["home_error_upper_deg"] == pytest.approx(0.03)
    assert report["power_restore_without_motion_before_local_home"]
    assert report["cycles"][-1]["seconds_to_settled_readback"] == 7


@pytest.mark.parametrize("fault", [
    "mechanical_error", "controller_flag", "motion_at_power_restore", "missing_power_cycle", "missing_cycle", "one_approach",
])
def test_homing_retains_failed_measurements_and_never_qualifies_them(tmp_path, fault):
    trial, travel, configuration = trial_fixture(tmp_path)
    last = trial["cycles"][-1]
    if fault == "mechanical_error":
        last["settled"]["mechanical_deg"]["ra"] = 0.099
    elif fault == "controller_flag":
        path = tmp_path / last["settled"]["readback"]
        original = json.loads(path.read_bytes())["mount"]
        replace_readback(tmp_path, last["settled"], mount={
            **original, "status_reply": original["status_reply"].replace("H", ""),
            "at_home": True,  # The structured convenience flag cannot override the wire reply.
        })
    elif fault == "motion_at_power_restore":
        last["power_cycle"]["restored_without_motion"] = False
    elif fault == "missing_power_cycle":
        last.pop("power_cycle")
    elif fault == "missing_cycle":
        trial["cycles"].pop(0)
    elif fault == "one_approach":
        for cycle in trial["cycles"]:
            cycle["start"]["mechanical_deg"]["ra"] = abs(cycle["start"]["mechanical_deg"]["ra"])

    report = assess_homing(tmp_path, trial, travel, configuration)
    assert not report["homing_pass"]
    if fault == "mechanical_error":
        assert report["axes"]["ra"]["home_error_upper_deg"] == pytest.approx(0.109)
        assert report["cycles"][-1]["controller_reported_home"]
    elif fault == "controller_flag":
        assert report["failed_cycles"]["controller_reported_home"] == [last["id"]]


def test_rejects_changed_config_reused_readback_and_mixed_provenance(tmp_path):
    trial, travel, configuration = trial_fixture(tmp_path)
    with pytest.raises(ValueError, match="matching travel and unchanged configuration"):
        assess_homing(tmp_path, trial, travel, configuration + b"\n")
    last = trial["cycles"][-1]["start"]
    saved = dict(last)
    changed = controller_record(at=stamp(200), replies={b":GX92#": b"790.000#"})
    (tmp_path / last["readback"]).write_bytes(changed)
    with pytest.raises(ValueError, match="selected digest"):
        assess_homing(tmp_path, trial, travel, configuration)
    last["sha256"] = sha256(changed).hexdigest()
    with pytest.raises(ValueError, match="selected controller configuration"):
        assess_homing(tmp_path, trial, travel, configuration)
    last.update(trial["cycles"][-2]["start"])
    with pytest.raises(ValueError, match="distinct, ordered"):
        assess_homing(tmp_path, trial, travel, configuration)

    last.update(saved)
    (tmp_path / last["readback"]).write_bytes(controller_record(at=stamp(200)))
    replace_readback(tmp_path, last, provenance="controller-reported")
    with pytest.raises(ValueError, match="matching provenance"):
        assess_homing(tmp_path, trial, travel, configuration)
