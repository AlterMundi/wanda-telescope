from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
import subprocess
import sys

import pytest

from dev_tools.measure_mount_goto import measure_goto
from mount.axis_calibration import calibrate
from mount.slew_trace import screen_slew
from tests.test_mount_astrometry import EPOCH_NS, NODE, frame
from tests.test_mount_axis_calibration import angles_for
from tests.test_mount_homing_trial import stamp
from tests.test_mount_slew_trace import (
    bound_trace, calibration_inputs, keep, pose_readback, sample, trace,
)
from utils.observation import manifest_bytes


@pytest.fixture
def goto_trial(tmp_path, bound_trace):
    template, travel, _, axis_selection = bound_trace
    trial = {
        "schema": "wanda.mount-goto-trial/v1", "provenance": "simulated", "node_id": NODE,
        "assembly_id": template["assembly_id"], "allowed_pier_sides": ["east", "west"],
        "max_pointing_error_arcsec": 6, "min_target_margin_px": 1, "max_exposure_delay_s": 6,
        "min_target_separation_deg": 10, "pointings": [],
    }
    epoch_s = EPOCH_NS // 10**9
    for index, ra in enumerate((359.999, 40, 80, 120, 160)):
        offset = 200 * index
        side, previous_side = ("west", "east") if index % 2 == 0 else ("east", "west")
        finish_ra, finish_dec = (22 + index, -18 + index) if side == "west" else (-12 - index, 8 + index)
        start_ra, start_dec = (-12, 8) if side == "west" else (22, -18)
        calibration = manifest_bytes(calibrate(tmp_path, {
            **axis_selection, "target": {"pier_side": side, "instrument_deg": angles_for(side, finish_ra, finish_dec)},
        }, travel))
        after = keep(tmp_path, f"goto-{index}-after.json", pose_readback(offset + 135, side, finish_ra, finish_dec))
        before = keep(tmp_path, f"goto-{index}-before.json", pose_readback(offset + 50, previous_side, start_ra, start_dec))
        slew = screen_slew({
            **template, "axis_report_sha256": sha256(calibration).hexdigest(), "started_at_utc": stamp(offset + 60),
            "start_pier_side": previous_side, "finish": {"state": "settled", "pier_side": side}, "waypoints": [],
            "configuration_readbacks": {"before": before, "after": after}, "samples": [
                sample(0, start_ra, start_dec), sample(32, 0, 0), sample(69, finish_ra, finish_dec),
            ],
        }, travel, calibration, root=tmp_path)
        assert slew["slew_trial_pass"]
        record = keep(tmp_path, f"goto-{index}-slew.json", manifest_bytes(slew))
        step = int(datetime.fromisoformat(stamp(offset + 138)).astimezone(timezone.utc).timestamp()) - epoch_s
        image = frame(tmp_path, f"goto-{index}-image", (ra + 0.001) % 360, step)
        trial["pointings"].append({
            **image, "command_id": f"goto-{index}", "commanded_at_utc": stamp(offset + 58), "target_icrs_deg": [ra, 0],
            "slew_report": record["readback"], "slew_report_sha256": record["sha256"], "settled_readback": after,
            "solution_uncertainty_arcsec": 0.5,
        })
    return trial


def run_goto(root, trial):
    path = root / "goto-trial.json"
    raw = manifest_bytes(trial)
    path.write_bytes(raw)
    result = subprocess.run(
        [sys.executable, "-m", "dev_tools.measure_mount_goto", str(path)], capture_output=True, text=True, timeout=15,
    )
    return result, sha256(raw).hexdigest()


def test_cli_qualifies_five_pinned_slews_with_covered_pier_sides(tmp_path, goto_trial):
    run, digest = run_goto(tmp_path, goto_trial)
    assert run.returncode == 0, run.stderr
    report = json.loads(run.stdout)
    assert report["trial_sha256"] == digest
    assert report["provenance"] == "simulated" and report["goto_trial_pass"]
    assert report["observed_pier_sides"] == ["east", "west"]
    assert report["worst_pointing_error_upper_arcsec"] == pytest.approx(4.1)
    assert report["longest_observed_command_to_settle_s"] == 71
    assert {point["exposure_delay_after_readback_s"] for point in report["pointings"]} == {3}
    assert report["pointings"][0]["target_margin_px"] == pytest.approx(4)
    assert report["pointings"][0]["controller_reported_coordinates"]["ra"] == "23:59:59"
    assert report["pointings"][0]["settled_readback_sha256"] == goto_trial["pointings"][0]["settled_readback"]["sha256"]


def test_failed_sky_or_delayed_capture_preserves_independent_mechanical_result(tmp_path, goto_trial):
    goto_trial["pointings"][0]["target_icrs_deg"] = [359.992, 0]
    goto_trial["max_exposure_delay_s"] = 2
    run, _ = run_goto(tmp_path, goto_trial)
    assert run.returncode == 2, run.stderr
    report = json.loads(run.stdout)
    assert not report["goto_trial_pass"]
    point = report["pointings"][0]
    assert point["checks"] == {
        "settled_slew_inside_travel": True, "exposure_delay": False,
        "sky_error": False, "target_in_frame_with_margin": False,
    }


def test_short_coverage_and_nearby_targets_are_inconclusive(tmp_path, goto_trial):
    trial = deepcopy(goto_trial)
    trial["pointings"] = trial["pointings"][::2]
    short = measure_goto(tmp_path, trial)
    assert short["checks"]["all_pointings_pass"]
    assert not short["checks"]["enough_pointings"] and not short["checks"]["all_selected_pier_sides_observed"]
    goto_trial["min_target_separation_deg"] = 50
    clustered = measure_goto(tmp_path, goto_trial)
    assert clustered["checks"]["all_pointings_pass"]
    assert not clustered["checks"]["targets_separated"]


@pytest.mark.parametrize(("case", "message"), [
    ("changed_report", "selected SHA-256"),
    ("unbound_readback", "exact settled controller readback"),
    ("early_exposure", "before the exposure start"),
    ("relabelled_slew", "selected assembly and provenance"),
])
def test_sky_report_refuses_unbound_or_misordered_evidence(tmp_path, goto_trial, case, message):
    point = goto_trial["pointings"][0]
    if case == "changed_report":
        with (tmp_path / point["slew_report"]).open("ab") as handle:
            handle.write(b"\n")
    elif case == "unbound_readback":
        point["settled_readback"] = goto_trial["pointings"][1]["settled_readback"]
    elif case == "early_exposure":
        instant = int(datetime.fromisoformat(stamp(128)).timestamp()) - EPOCH_NS // 10**9
        point.update(frame(tmp_path, "early", 359.999, instant))
    else:
        goto_trial["provenance"] = "physical"
    with pytest.raises(ValueError, match=message):
        measure_goto(tmp_path, goto_trial)
