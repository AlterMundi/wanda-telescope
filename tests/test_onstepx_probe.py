from collections import deque

import pytest

from dev_tools.probe_onstepx import ProbeError, private_snapshot_path, publish_snapshot, read_controller


REPLIES = {
    b":GVP#": b"On-Step#",
    b":GVN#": b"10.29f#",
    b":GVH#": b"Test pinmap#",
    b":GU#": b"nNPHBEo32:#",
    b":GR#": b"23:59:59#",
    b":GD#": b"-41*18:07#",
}
STATIONARY_REPLIES = {**REPLIES, b":GU#": b"nNpET320#", b":GX42#": b"-179.610000#", b":GX43#": b"+5.250000#"}


class TestPort:
    __test__ = False

    def __init__(self, responses):
        self.responses = responses
        self.sent = []
        self.pending = deque()

    def write(self, command):
        self.sent.append(command)
        reply = self.responses[command]
        if isinstance(reply, deque):
            reply = reply.popleft()
        self.pending = deque(bytes([byte]) for byte in reply)
        return len(command)

    def read(self, size):
        assert size == 1
        return self.pending.popleft() if self.pending else b""


def test_probe_reads_only_the_six_pinned_queries_and_decodes_status():
    port = TestPort(REPLIES)
    result = read_controller(port, timeout=1, simulated=True)

    assert port.sent == list(REPLIES)
    assert result["provenance"] == "simulated"
    assert result["firmware"] == {"product": "On-Step", "version": "10.29f", "pinmap": "Test pinmap"}
    assert result["mount"] == {
        "geometry": "gem", "pier_side": None, "tracking": False, "goto_active": False,
        "at_home": True, "homing": False, "auto_home_at_boot": True, "park": "parked",
        "pulse_guide_rate_code": 3, "guide_rate_code": 2, "error_code": 10, "status_reply": "nNPHBEo32:",
    }
    assert result["reported_coordinates"] == {"ra": "23:59:59", "declination": "-41*18:07"}


@pytest.mark.parametrize("reply", [b"Other instrument#", b"On-Step", b"#", b"\nOn-Step#"])
def test_probe_stops_at_unverified_product(reply):
    port = TestPort({**REPLIES, b":GVP#": reply})
    with pytest.raises(ProbeError):
        read_controller(port, timeout=1)
    assert port.sent == [b":GVP#"]


def test_bad_packed_status_prevents_coordinate_reads():
    port = TestPort({**REPLIES, b":GU#": b"nNpFEo320#"})
    with pytest.raises(ProbeError, match="one park state"):
        read_controller(port, timeout=1)
    assert port.sent == list(REPLIES)[:4]


def test_probe_rejects_bad_coordinate_from_recognized_controller():
    port = TestPort({**REPLIES, b":GD#": b"+90*00:01#"})
    with pytest.raises(ProbeError, match="coordinate range"):
        read_controller(port, timeout=1)


def test_probe_accepts_high_precision_already_selected_by_controller():
    replies = {**REPLIES, b":GR#": b"24:00:00.0000#", b":GD#": b"+90*00:00.000#"}
    result = read_controller(TestPort(replies), timeout=1, simulated=True)
    assert result["reported_coordinates"] == {"ra": "24:00:00.0000", "declination": "+90*00:00.000"}


def test_stationary_probe_brackets_the_coordinates_with_fixed_instrument_queries():
    port = TestPort(STATIONARY_REPLIES)
    result = read_controller(port, timeout=1, simulated=True, stationary_axes=True)

    assert port.sent == [
        b":GVP#", b":GVN#", b":GVH#", b":GU#", b":GX42#", b":GX43#", b":GR#", b":GD#", b":GX42#", b":GX43#", b":GU#",
    ]
    assert result["mount"]["pier_side"] == "east"
    assert result["instrument_axes"] == {"angles_deg": {"axis1": -179.61, "axis2": 5.25}, "stationary_bracket": True}


@pytest.mark.parametrize("status", [b"NpET320#", b"npET320#", b"nNpAW320#", b"nNpET321#", b"nNpGwET320#", b"nNphET320#"])
def test_stationary_probe_refuses_active_non_gem_or_faulted_state(status):
    port = TestPort({**STATIONARY_REPLIES, b":GU#": status})
    with pytest.raises(ProbeError, match="idle GEM"):
        read_controller(port, timeout=1, stationary_axes=True)
    assert port.sent == list(REPLIES)[:4]


def test_stationary_probe_requires_firmware_angle_format():
    port = TestPort({**STATIONARY_REPLIES, b":GX42#": b"-179*36:36#"})
    with pytest.raises(ProbeError, match="instrument-axis reply"):
        read_controller(port, timeout=1, stationary_axes=True)


@pytest.mark.parametrize("command, final_reply", [(b":GU#", b"nNpEW320#"), (b":GX42#", b"-179.609999#")])
def test_stationary_probe_rejects_a_changed_angle_or_status(command, final_reply):
    port = TestPort({**STATIONARY_REPLIES, command: deque((STATIONARY_REPLIES[command], final_reply))})
    with pytest.raises(ProbeError, match="changed during the stationary sample"):
        read_controller(port, timeout=1, stationary_axes=True)


def test_snapshot_brackets_tracking_status_without_a_control_command():
    tracking = {**REPLIES, b":GU#": b"NpET320#"}
    port = TestPort(tracking)
    result = read_controller(port, timeout=1, simulated=True, status_bracket=True)
    assert port.sent == [*REPLIES, b":GU#"]
    assert result["mount"]["tracking"] is True and result["status_bracket"] is True
    opened, closed = result["status_interval_utc"]
    assert result["read_started_at_utc"] <= opened <= closed <= result["read_at_utc"]
    port = TestPort({**tracking, b":GU#": deque((tracking[b":GU#"], STATIONARY_REPLIES[b":GU#"]))})
    with pytest.raises(ProbeError, match="state changed during the coordinate sample"):
        read_controller(port, timeout=1, status_bracket=True)


def test_snapshot_is_private_and_replaced_as_a_complete_file(tmp_path):
    directory = tmp_path / "snapshots"
    directory.mkdir()
    directory.chmod(0o755)
    with pytest.raises(ProbeError, match="private directory"):
        private_snapshot_path(directory / "status.json")
    directory.chmod(0o700)
    path = private_snapshot_path(directory / "status.json")
    publish_snapshot(path, '{"snapshot":1}')
    with path.open() as previous:
        publish_snapshot(path, '{"snapshot":2}')
        assert previous.read() == '{"snapshot":1}'
    assert path.read_text() == '{"snapshot":2}'
    assert path.stat().st_mode & 0o077 == 0
    assert list(directory.iterdir()) == [path]
