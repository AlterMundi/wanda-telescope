from collections import deque

import pytest

from dev_tools.probe_onstepx import ProbeError, read_controller


REPLIES = {
    b":GVP#": b"On-Step#",
    b":GVN#": b"10.29f#",
    b":GVH#": b"Test pinmap#",
    b":GU#": b"nNPHBEo32:#",
    b":GR#": b"23:59:59#",
    b":GD#": b"-41*18:07#",
}


class TestPort:
    __test__ = False

    def __init__(self, responses):
        self.responses = responses
        self.sent = []
        self.pending = deque()

    def write(self, command):
        self.sent.append(command)
        self.pending = deque(bytes([byte]) for byte in self.responses[command])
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
