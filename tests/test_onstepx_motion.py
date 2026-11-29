from collections import deque

import pytest

from mount.onstepx_motion import ControllerRefused, ControllerUncertain, GoToTarget, OnStepXMotion
from tests.test_onstepx_probe import TestPort


FIRMWARE = {"product": "On-Step", "version": "10.29f", "pinmap": "Test pinmap"}
TARGET = GoToTarget("12:34:56.7890", "-41*18:07.125", "west")
INITIAL = [b":GVP#", b":GVN#", b":GVH#", b":GU#"]
SET_TARGET = [b":Sr12:34:56.7890#", b":Sd-41*18:07.125#", b":GrH#", b":GdH#", b":MD#"]
OFFSETS = [b":GXTR#", b":GXTD#"]
READY = b"nNpET320#"
TRACKING = b"NpET320#"
SLEWING = b"pET320#"
REPLIES = {
    b":GVP#": b"On-Step#", b":GVN#": b"10.29f#", b":GVH#": b"Test pinmap#", b":GU#": READY,
    b":Sr12:34:56.7890#": b"1", b":Sd-41*18:07.125#": b"1",
    b":GrH#": b"12:34:56.7890#", b":GdH#": b"-41*18:07.125#", b":MD#": b"1", b":MS#": b"0",
    b":GXTR#": b"0.00000000#", b":GXTD#": b"-0.00000000#",
    b":Q#": b"", b":Td#": b"1", b":TQ#": b"", b":Te#": b"1",
}


class MotionPort(TestPort):
    @property
    def in_waiting(self):
        return len(self.pending)


def connected(**options):
    port = MotionPort({**REPLIES, **options.get("replies", {})})
    return port, OnStepXMotion(port, FIRMWARE, timeout=0.05)


def test_goto_checks_target_pier_side_and_local_permit_before_one_movement():
    port, controller = connected(replies={b":GU#": deque((READY, READY, READY, SLEWING))})
    choices = []
    def permit(target, origin):
        choices.append((target, origin))
        assert port.sent[-1] == b":MD#"
        return True
    receipt = controller.goto(TARGET, permits=permit)
    assert choices == [(TARGET, "east")]
    assert port.sent == [*INITIAL, b":GU#", *SET_TARGET, b":GU#", *OFFSETS, b":MS#", b":GU#"]
    assert receipt["reply"] == "0" and receipt["controller_status"]["goto_active"]
    assert "completed" not in receipt and receipt["firmware"] == FIRMWARE


@pytest.mark.parametrize(("replies", "permit", "message"), [
    ({b":Sd-41*18:07.125#": b"0"}, True, "refused the target DEC"),
    ({b":GrH#": b"12:34:56.7891#"}, True, "stored target differs"),
    ({b":MD#": b"0"}, True, "destination and path"),
    ({b":MD#": b"2"}, True, "destination and path"),
    ({}, False, "destination and path"),
    ({b":GU#": deque((READY, READY, b"nNpEW320#"))}, True, "state changed"),
    ({b":GXTR#": b"0.02500000#"}, True, "zero custom tracking offsets"),
])
def test_unready_path_cannot_trigger_goto(replies, permit, message):
    port, controller = connected(replies=replies)
    with pytest.raises(ControllerRefused, match=message):
        controller.goto(TARGET, permits=lambda *_: permit)
    assert b":MS#" not in port.sent


@pytest.mark.parametrize("response", (b"", b"?", b"6", b"0#"))
def test_lost_malformed_or_refused_movement_is_never_replayed(response):
    port, controller = connected(replies={b":MS#": response})
    with pytest.raises(ControllerUncertain):
        controller.goto(TARGET, permits=lambda *_: True)
    with pytest.raises(ControllerUncertain, match="fenced"):
        controller.goto(TARGET, permits=lambda *_: True)
    assert port.sent.count(b":MS#") == 1


def test_reads_identity_and_never_moves_a_parked_or_unselected_controller():
    wrong = MotionPort({**REPLIES, b":GVN#": b"10.28f#"})
    with pytest.raises(ControllerRefused, match="firmware identity"):
        OnStepXMotion(wrong, FIRMWARE, timeout=0.05)
    assert wrong.sent == [b":GVP#", b":GVN#"]
    port, controller = connected(replies={b":GU#": b"nNPET320#"})
    with pytest.raises(ControllerRefused, match="unparked"):
        controller.start_sidereal(permits=lambda _: True)
    assert port.sent == [*INITIAL, b":GU#"]


def test_start_tracking_requires_local_permit_and_observes_selected_state():
    port, controller = connected(replies={b":GU#": deque((READY, READY, READY, TRACKING))})
    receipt = controller.start_sidereal(permits=lambda side: side == "east")
    assert receipt["operation"] == "track" and receipt["controller_status"]["tracking"]
    assert port.sent == [*INITIAL, b":GU#", b":GU#", *OFFSETS, b":TQ#", b":Te#", b":GU#"]
    refused, controller = connected()
    with pytest.raises(ControllerRefused, match="local permit"):
        controller.start_sidereal(permits=lambda _: False)
    assert refused.sent == [*INITIAL, b":GU#"]


def test_an_acknowledgement_with_a_fault_or_stale_tracking_state_fences_future_commands():
    port, controller = connected(replies={b":GU#": deque((READY, READY, READY, b"pET321#"))})
    with pytest.raises(ControllerUncertain, match="acknowledged but"):
        controller.goto(TARGET, permits=lambda *_: True)
    with pytest.raises(ControllerUncertain, match="fenced"):
        controller.status()
    assert port.sent.count(b":MS#") == 1

    port, controller = connected()
    with pytest.raises(ControllerUncertain, match="selected tracking state"):
        controller.start_sidereal(permits=lambda _: True)
    assert port.sent.count(b":Te#") == 1


@pytest.mark.parametrize(("status", "reported_idle"), [(READY, True), (SLEWING, False)])
def test_stop_aborts_slew_and_disables_tracking_separately(status, reported_idle):
    port, controller = connected(replies={b":GU#": deque((SLEWING, status))})
    receipt = controller.stop()
    assert port.sent == [*INITIAL, b":Q#", b":Td#", b":GU#"]
    assert receipt["controller_idle_reported"] is reported_idle


@pytest.mark.parametrize(("ra", "dec"), [
    ("12:34:56.7890#:Q", "-41*18:07.125"),
    ("24:00:00.0000", "-41*18:07.125"),
    ("00:00:00.0000", "+90*00:00.001"),
])
def test_native_target_input_has_no_unchecked_wire_fields(ra, dec):
    with pytest.raises(ValueError):
        GoToTarget(ra, dec, "west")
