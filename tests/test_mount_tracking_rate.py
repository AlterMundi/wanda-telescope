from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import subprocess
import sys

import numpy as np
import pytest

from camera.pi_still import save_still_evidence
from dev_tools.export_pi_observation import export_pi_observation
from dev_tools.probe_onstepx import read_controller
from mount.equatorial_bench import SIDEREAL_RATE_DEG_S
from mount.tracking_rate import assess_tracking
from tests.test_mount_travel_limits import TRIAL, assess
from tests.test_onstepx_probe import REPLIES, TestPort
from utils.observation import manifest_bytes


NODE = "wanda-tracking-fixture"
EPOCH = datetime(2025, 1, 1, tzinfo=timezone.utc)


def time_at(seconds):
    return (EPOCH + timedelta(seconds=seconds)).isoformat()


def snapshot(root, second, status=b"NpET320#"):
    reading = read_controller(TestPort({**REPLIES, b":GU#": status}), timeout=1, simulated=True, status_bracket=True)
    reading["read_started_at_utc"], reading["read_at_utc"] = time_at(second - 0.25), time_at(second + 0.25)
    reading["status_interval_utc"] = [time_at(second - 0.2), time_at(second + 0.2)]
    contents = manifest_bytes(reading)
    file = root / f"readback-{second}.json"
    file.write_bytes(contents)
    return {"readback": file.name, "sha256": sha256(contents).hexdigest(), "measured_at_utc": time_at(second)}


def timed_frame(root, name, started, duration):
    jpeg = root / f"{name}.jpg"
    save_still_evidence(jpeg, np.full((12, 16, 3), 12, dtype=np.uint8), {
        "ExposureTime": duration * 1_000_000,
        "AnalogueGain": 1.25,
        "FrameWallClock": int(EPOCH.timestamp() + started) * 1_000_000_000,
    }, time_at(started + duration + 1), {})
    bundle = root / name
    export_pi_observation(jpeg, bundle, node_id=NODE, source={"kind": "simulated", "fixture_id": "tracking-rate"})
    return {"bundle": bundle.name, "manifest_sha256": sha256((bundle / "latest.json").read_bytes()).hexdigest()}


def tracking_fixture(root, sign=1):
    raw = manifest_bytes(assess(TRIAL))
    (root / "travel.json").write_bytes(raw)
    samples = [
        {**snapshot(root, step), "mechanical_deg": {"ra": -0.02 + sign * step * SIDEREAL_RATE_DEG_S, "dec": 4}}
        for step in range(0, 121, 30)
    ]
    return {
        "schema": "wanda.mount-tracking-rate-trial/v1", "provenance": "simulated", "assembly_id": TRIAL["assembly_id"],
        "node_id": NODE, "pier_side": "east", "ra_tracking_sign": sign,
        "travel_report": "travel.json", "travel_report_sha256": sha256(raw).hexdigest(),
        "angle_measurement": "Synthetic independent encoder scale", "speed_cap_source": "Simulated tested full drive rates",
        "time_uncertainty_s": 0.05, "angle_uncertainty_deg": {"ra": 0.00025, "dec": 0.00025},
        "speed_cap_deg_s": {"ra": 0.75, "dec": 0.75}, "min_duration_s": 110, "max_gap_s": 32,
        "max_ra_rate_error_arcsec_s": 0.08, "max_dec_excursion_arcsec": 4,
        "samples": samples, "exposures": [timed_frame(root, "one-minute", 12, 60)],
    }


def run_trial(root, trial):
    raw = manifest_bytes(trial)
    path = root / "tracking.json"
    path.write_bytes(raw)
    run = subprocess.run([sys.executable, "-m", "mount.tracking_rate", str(path)], capture_output=True, text=True, timeout=15)
    return run, sha256(raw).hexdigest()


@pytest.mark.parametrize("sign", (1, -1))
def test_measured_direction_rate_and_timing_for_either_configured_sign(tmp_path, sign):
    trial = tracking_fixture(tmp_path, sign)
    run, digest = run_trial(tmp_path, trial)
    assert run.returncode == 0, run.stderr
    result = json.loads(run.stdout)
    assert result["trial_sha256"] == digest and result["tracking_rate_pass"]
    assert result["mean_ra_rate_arcsec_s"] == pytest.approx(sign * 15.041, abs=0.001)
    assert result["duration_lower_s"] == pytest.approx(119.9) and result["max_sample_gap_upper_s"] == pytest.approx(30.1)
    assert result["ra_rate_error_upper_arcsec_s"] == pytest.approx(0.02756, abs=0.0001)
    assert result["dec_excursion_upper_arcsec"] == pytest.approx(1.8)
    assert result["exposures"][0]["exposure_us"] == 60_000_000
    assert result["exposures"][0]["exposure_interval_utc"] == [time_at(12), time_at(72)]


@pytest.mark.parametrize(("case", "failed"), [
    ("wrong_direction", "signed_ra_rate"),
    ("declination_drift", "dec_excursion"),
    ("guide_active", "tracking_observed_at_all_samples"),
    ("solar_rate", "tracking_observed_at_all_samples"),
    ("other_pier", "tracking_observed_at_all_samples"),
    ("sparse", "sample_spacing"),
    ("unqualified_path", "travel"),
    ("exposure_outside", "selected_exposures_inside_samples"),
])
def test_inconclusive_runs_preserve_independent_measurements(tmp_path, case, failed):
    trial = tracking_fixture(tmp_path)
    if case == "wrong_direction":
        trial["ra_tracking_sign"] = -1
    elif case == "declination_drift":
        trial["samples"][2]["mechanical_deg"]["dec"] += 0.04
    elif case in ("guide_active", "solar_rate", "other_pier"):
        flag = {"guide_active": b"NpGET320#", "solar_rate": b"NpOET320#", "other_pier": b"NpEW320#"}[case]
        trial["samples"][2].update(snapshot(tmp_path, 60, flag))
    elif case == "sparse":
        trial["samples"].pop(2)
    elif case == "unqualified_path":
        for item in trial["samples"]:
            item["mechanical_deg"]["ra"] += 91
    else:
        trial["exposures"] = [timed_frame(tmp_path, "late", 80, 60)]
    result = assess_tracking(tmp_path, trial)
    assert not result["tracking_rate_pass"] and not result["checks"][failed]


def test_refuses_measurement_outside_observed_status_and_changes_in_hash(tmp_path):
    trial = tracking_fixture(tmp_path)
    trial["samples"][0]["measured_at_utc"] = time_at(-0.21)
    with pytest.raises(ValueError, match="must fit within its readback"):
        assess_tracking(tmp_path, trial)
    trial["samples"][0]["measured_at_utc"] = time_at(0)
    trial["samples"][0]["sha256"] = "0" * 64
    with pytest.raises(ValueError, match="selected SHA-256"):
        assess_tracking(tmp_path, trial)
