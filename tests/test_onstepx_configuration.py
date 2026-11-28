from collections import deque
from datetime import datetime, timedelta
from hashlib import sha256
import json
import subprocess
import sys

import pytest

from dev_tools.probe_onstepx import CONFIG_QUERIES, ProbeError, read_controller
from mount.onstepx_config_check import comparison
from tests.test_mount_travel_limits import TRIAL, assess
from tests.test_onstepx_probe import STATIONARY_REPLIES, TestPort
from utils.observation import manifest_bytes


SETTINGS_REPLIES = {
    b":GXEe#": b"-90#", b":GXEw#": b"93#", b":GXEC#": b"-80#", b":GXED#": b"80#",
    b":GXE4#": b"1280#", b":GXE5#": b"1920#", b":GXE9#": b"10#", b":GXEA#": b"12#",
    b":Gh#": b"+5*#", b":Go#": b"85*#", b":GXEM#": b"1#",
    b":GX92#": b"800.000#", b":GX93#": b"800.000#", b":GX99#": b"700.000#",
    b":GX95#": b"0#", b":GX96#": b"E#", b":h?#": b"1,-30,15#",
}
REPLIES = {**STATIONARY_REPLIES, **SETTINGS_REPLIES, b":GU#": b"nNpvET320#"}


def test_readonly_configuration_brackets_every_setting_and_both_instrument_axes():
    port = TestPort(REPLIES)
    result = read_controller(port, timeout=1, simulated=True, configuration=True)
    observed = result["configuration"]

    assert observed["wire_readback"]["axis1_min_deg"] == "-90"
    assert observed["wire_readback"]["home_sense_and_offsets_arcsec"] == "1,-30,15"
    assert observed["auto_home_at_boot"] is False and observed["flip_home_mode"] == "visit"
    assert result["instrument_axes"]["stationary_bracket"] is True
    reads = [command for _, command, _ in CONFIG_QUERIES]
    assert port.sent == [b":GVP#", b":GVN#", b":GVH#", b":GU#", b":GX42#", b":GX43#",
                         *reads, b":GR#", b":GD#", *reads, b":GX42#", b":GX43#", b":GU#"]


def test_configuration_refuses_changed_settings_and_inconsistent_flip_reply():
    port = TestPort({**REPLIES, b":GXEw#": deque((b"93#", b"95#"))})
    with pytest.raises(ProbeError, match="configuration changed"):
        read_controller(port, timeout=1, configuration=True)
    port = TestPort({**REPLIES, b":GX95#": b"1#"})
    with pytest.raises(ProbeError, match="flip status"):
        read_controller(port, timeout=1, configuration=True)
    port = TestPort({**REPLIES, b":GX92#": b"oops#"})
    with pytest.raises(ProbeError, match="configuration reply for :GX92#"):
        read_controller(port, timeout=1, configuration=True)


def controller_record(*, at, replies=None):
    port = TestPort({**REPLIES, **(replies or {})})
    reading = read_controller(port, timeout=1, simulated=True, configuration=True)
    reading["read_at_utc"] = at
    reading["read_started_at_utc"] = (datetime.fromisoformat(at) - timedelta(milliseconds=100)).isoformat()
    return manifest_bytes(reading)


@pytest.fixture
def trial():
    travel = manifest_bytes(assess(TRIAL))
    reference = controller_record(at="2025-12-01T03:10:00Z")
    selection = {
        "schema": "wanda.onstepx-bench-selection/v1", "assembly_id": TRIAL["assembly_id"], "provenance": "simulated",
        "travel_report_sha256": sha256(travel).hexdigest(), "reference_readback_sha256": sha256(reference).hexdigest(),
    }
    return selection, travel, reference


def test_readback_matches_same_configuration_at_a_different_pier_side(trial):
    current = controller_record(at="2025-12-01T03:20:00Z", replies={b":GU#": b"nNpvEW320#", b":GX42#": b"43.123000#"})
    result = comparison(*trial, current)

    assert result["configuration_match"] and result["changed_settings"] == {}
    assert result["input_provenance"] == "simulated"
    assert result["current_readback_sha256"] == sha256(current).hexdigest()


def test_detects_controller_limit_slew_configuration_and_flip_changes(trial):
    current = controller_record(at="2025-12-01T03:20:00Z", replies={
        b":GU#": b"nNpBuEW320#", b":GXEw#": b"95#", b":GX92#": b"780.000#", b":GVN#": b"10.29g#",
    })
    result = comparison(*trial, current)

    assert not result["configuration_match"]
    assert result["changed_settings"] == {
        "firmware.version": {"bench": "10.29f", "current": "10.29g"},
        "configuration.axis1_max_deg": {"bench": "93", "current": "95"},
        "configuration.slew_current_us_per_step": {"bench": "800.000", "current": "780.000"},
        "status_settings.auto_home_at_boot": {"bench": False, "current": True},
        "status_settings.flip_home_mode": {"bench": "visit", "current": "pause"},
    }


def test_refuses_reused_reference_tampered_settings_and_mismatched_provenance(trial):
    selection, travel, reference = trial
    with pytest.raises(ValueError, match="after the bench reference"):
        comparison(*trial, reference)
    current = json.loads(controller_record(at="2025-12-01T03:20:00Z"))
    current["configuration"]["flip_home_mode"] = "direct"
    with pytest.raises(ValueError, match="serialized replies"):
        comparison(*trial, manifest_bytes(current))
    current["provenance"] = "controller-reported"
    with pytest.raises(ValueError, match="matching provenance"):
        comparison(*trial, manifest_bytes(current))
    with pytest.raises(ValueError, match="exact reference"):
        comparison(selection, travel, reference + b"\n", manifest_bytes(current))


def test_comparison_cli_reports_configuration_drift(tmp_path, trial):
    selection, travel, reference = trial
    current = controller_record(at="2025-12-01T03:20:00Z", replies={b":GXEw#": b"95#"})
    raw_selection = manifest_bytes(selection)
    paths = [tmp_path / f"{name}.json" for name in ("selection", "travel", "reference", "current")]
    for path, contents in zip(paths, (raw_selection, travel, reference, current)):
        path.write_bytes(contents)
    run = subprocess.run([sys.executable, "-m", "mount.onstepx_config_check", *map(str, paths)],
                         capture_output=True, text=True, timeout=10)
    result = json.loads(run.stdout)
    assert run.returncode == 2 and not result["configuration_match"]
    assert result["selection_sha256"] == sha256(raw_selection).hexdigest()
