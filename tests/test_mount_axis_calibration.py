from hashlib import sha256
import json
import subprocess
import sys

import pytest

from dev_tools.probe_onstepx import read_controller
from mount.axis_calibration import calibrate, wrapped_delta
from tests.test_mount_travel_limits import TRIAL, assess
from tests.test_onstepx_probe import STATIONARY_REPLIES, TestPort
from utils.observation import manifest_bytes


def angles_for(side, ra, dec):
    if side == "east":
        return {"axis1": wrapped_delta(ra - 175), "axis2": wrapped_delta(8 - dec)}
    return {"axis1": wrapped_delta(-160 - ra), "axis2": wrapped_delta(dec + 12)}


@pytest.fixture
def trial(tmp_path):
    travel = manifest_bytes(assess(TRIAL))
    selection = {
        "provenance": "simulated", "assembly_id": TRIAL["assembly_id"], "travel_report_sha256": sha256(travel).hexdigest(),
        "max_residual_deg": {"ra": 0.12, "dec": 0.12}, "measurement_uncertainty_deg": {"ra": 0.03, "dec": 0.03},
        "pier_sides": ["east", "west"], "samples": [],
    }
    for side, code in (("east", "T"), ("west", "W")):
        for index, (ra, dec) in enumerate(((-55, -35), (-5, 0), (45, 35), (18, -14))):
            check = index == 3
            angles = angles_for(side, ra + (0.02 if check else 0), dec)
            replies = {
                **STATIONARY_REPLIES, b":GU#": f"nNpE{code}320#".encode(),
                b":GX42#": f'{angles["axis1"]:.6f}#'.encode(), b":GX43#": f'{angles["axis2"]:.6f}#'.encode(),
            }
            reading = read_controller(TestPort(replies), timeout=1, simulated=True, stationary_axes=True)
            data = manifest_bytes(reading)
            path = tmp_path / f"{side}-{index}.json"
            path.write_bytes(data)
            selection["samples"].append({
                "role": "check" if check else "fit", "readback": path.name,
                "sha256": sha256(data).hexdigest(), "mechanical_deg": {"ra": ra, "dec": dec},
            })
    return selection, travel


@pytest.mark.parametrize("side, signs", [("east", (1, -1)), ("west", (-1, 1))])
def test_calibrates_each_side_across_wrapped_instrument_angles(tmp_path, trial, side, signs):
    selection, travel = trial
    selection["target"] = {"pier_side": side, "instrument_deg": angles_for(side, 22, -18)}
    result = calibrate(tmp_path, selection, travel)

    assert result["input_provenance"] == "simulated"
    assert result["target"]["pier_side"] == side
    assert result["candidate_mechanical_deg"] == pytest.approx({"ra": 22, "dec": -18})
    ra, dec = (result["models"][side][axis] for axis in ("ra", "dec"))
    assert (ra["sign"], dec["sign"]) == signs
    assert ra["fit_span_deg"] == [-55, 45]
    assert ra["max_check_residual_deg"] == pytest.approx(0.02)
    assert dec["max_check_residual_deg"] == pytest.approx(0)


@pytest.mark.parametrize("ra", [44.9, 60, 94])
def test_target_cannot_use_unfitted_travel_or_the_uncertainty_margin(tmp_path, trial, ra):
    selection, travel = trial
    selection["target"] = {"pier_side": "east", "instrument_deg": angles_for("east", ra, -18)}
    result = calibrate(tmp_path, selection, travel)

    assert result["candidate_mechanical_deg"] is None
    assert result["unresolved_target_axes"] == ["ra"]


def test_inconsistent_fit_and_failed_holdout_keep_calibration_unqualified(tmp_path, trial):
    selection, travel = trial
    fit, check = (selection["samples"][index] for index in (1, 3))
    fit["mechanical_deg"]["ra"] = -4
    with pytest.raises(ValueError, match="inconsistent or ambiguous"):
        calibrate(tmp_path, selection, travel)
    fit["mechanical_deg"]["ra"] = -5
    check["mechanical_deg"]["ra"] = 18.5
    with pytest.raises(ValueError, match="Independent ra checks exceeded"):
        calibrate(tmp_path, selection, travel)


def test_rejects_mismatched_and_relabelled_evidence(tmp_path, trial):
    selection, travel = trial
    with pytest.raises(ValueError, match="matching travel report"):
        calibrate(tmp_path, selection, travel + b"\n")
    sample = selection["samples"][0]
    path = tmp_path / sample["readback"]
    reading = json.loads(path.read_bytes())
    reading["mount"]["pier_side"] = "west"
    updated = manifest_bytes(reading)
    path.write_bytes(updated)
    with pytest.raises(ValueError, match="selected SHA-256"):
        calibrate(tmp_path, selection, travel)
    sample["sha256"] = sha256(updated).hexdigest()
    with pytest.raises(ValueError, match="stationary GEM readback"):
        calibrate(tmp_path, selection, travel)


def test_cli_pins_selection_and_returns_an_unresolved_candidate_exit(tmp_path, trial):
    selection, travel = trial
    selection["target"] = {"pier_side": "east", "instrument_deg": angles_for("east", -32, 43)}
    selection_path = tmp_path / "selection.json"
    travel_path = tmp_path / "travel.json"
    raw_selection = manifest_bytes(selection)
    selection_path.write_bytes(raw_selection)
    travel_path.write_bytes(travel)
    run = subprocess.run(
        [sys.executable, "-m", "mount.axis_calibration", str(selection_path), str(travel_path)],
        capture_output=True, text=True, timeout=10,
    )
    assert run.returncode == 2, run.stderr
    result = json.loads(run.stdout)
    assert result["selection_sha256"] == sha256(raw_selection).hexdigest()
    assert result["travel_report_sha256"] == sha256(travel).hexdigest()
    assert result["unresolved_target_axes"] == ["dec"]
