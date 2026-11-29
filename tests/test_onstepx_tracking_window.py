from contextlib import closing
from dataclasses import replace

import pytest

import config
from dev_tools.onstepx_command_fixture import JournaledOnStepXFixture
from dev_tools.tracking_window import TrackingSample, TrackingWindow
from dev_tools.wanda_observation import MOUNT_COMMANDS, MOUNT_STATUS, NODE_ID, create_fixture
from mount.bench_review import review_bench
from mount.equatorial_bench import AxisPose
from mount.motion_journal import MotionConflict
from mount.onstepx_motion import OnStepXMotion
from tests.test_motion_journal import ACTOR, command
from tests.test_mount_axis_calibration import trial as calibration_inputs
from tests.test_mount_bench_review import assemble, selection
from tests.test_mount_travel_limits import watchdog_trial
from tests.test_onstepx_command_fixture import FixturePort, HOME
from tests.test_onstepx_motion import FIRMWARE, TARGET, TRACKING
from utils.observation import manifest_bytes
from web.observation_access import ObservationAccess


class BenchClock:
    def __init__(self):
        self.now = 0
        self.reading = TrackingSample(0, "east", AxisPose(0, 0), True, True, True, at_rest=True)

    def step(self, seconds, **sample):
        self.now += seconds
        self.reading = replace(self.reading, sampled_at=self.now, **sample)

    def read_rest_sample(self):
        if self.reading.sampled_at == self.now:
            self.step(0.000_001)
        return self.reading


def guarded(bench, clock):
    return TrackingWindow(
        bench, read_sample=lambda: clock.reading, clock=lambda: clock.now,
        duration_s=3, max_sample_age_s=0.5, max_check_gap_s=0.5, max_stop_s=1.5,
        uncertainty_deg={"ra": 0.1, "dec": 0.1}, read_rest_sample=clock.read_rest_sample,
    )


@pytest.fixture
def mounted(tmp_path, selection):
    bench = manifest_bytes(review_bench(tmp_path, selection))
    clock = BenchClock()
    guard = guarded(bench, clock)
    port = FixturePort()
    port.responses[b":MD#"] = b"0"
    cuts = []

    def inhibit(reason):
        cuts.append(reason)
        return True

    controller = OnStepXMotion(port, FIRMWARE, timeout=0.05)
    with closing(JournaledOnStepXFixture(
        controller, tmp_path / "journal", node_id=NODE_ID,
        targets={"fixed-field": replace(TARGET, pier_side="east"), "across-pier": TARGET},
        bench_revision=guard.bench_revision, permit=lambda *_: True, tracking=guard, inhibit=inhibit,
    )) as mount:
        mount.confirm_local_home(lambda _: True)
        yield mount, clock, port, cuts


def rejected(mount, request, reason):
    with pytest.raises(MotionConflict) as error:
        mount.command(ACTOR, request)
    assert error.value.code == reason


def test_missing_margin_prevents_tracking_start(mounted):
    mount, clock, port, cuts = mounted
    clock.step(0.1, pose=AxisPose(39.0, 0))
    rejected(mount, command(mount, "outside-margin", "track"), "MOTION_REFUSED")
    assert port.sent[-1] == b":GXTD#" and b":Te#" not in port.sent and not cuts


def test_pinned_watchdog_excursion_reserves_more_room_before_serial_motion(tmp_path, calibration_inputs, watchdog_trial):
    calibration, _ = calibration_inputs
    selection = assemble(tmp_path, calibration, {"geometry_provenance": "simulated", "continuous_clearance_pass": True},
                         stop_trial=watchdog_trial)
    report = review_bench(tmp_path, selection)
    assert report["bench_review_pass"]
    assert report["reports_sha256"]["travel"] == selection["reports"]["travel"]["sha256"]
    assert report["watchdog_stop_bounds"]["ra"] == pytest.approx({"excursion_upper_deg": 2.5, "fault_to_rest_upper_s": 1.53})
    previous = {name: value for name, value in report.items() if name != "watchdog_stop_bounds"}
    assert guarded(manifest_bytes(previous), BenchClock()).configuration()["guarded_ranges_deg"]["ra"] == pytest.approx([-37.9, 37.9])

    clock, port = BenchClock(), FixturePort()
    window = guarded(manifest_bytes(report), clock)
    ranges = window.configuration()["guarded_ranges_deg"]
    assert ranges["ra"] == pytest.approx([-36.6, 36.6])
    assert ranges["dec"] == pytest.approx([-26.9, 26.9])
    port.responses[b":MD#"] = b"0"
    with closing(JournaledOnStepXFixture(
        OnStepXMotion(port, FIRMWARE, timeout=0.05), tmp_path / "journal", node_id=NODE_ID,
        targets={"fixed-field": replace(TARGET, pier_side="east")},
        bench_revision=window.bench_revision, permit=lambda *_: True, tracking=window, inhibit=lambda _: True,
    )) as mount:
        mount.confirm_local_home(lambda _: True)
        clock.step(0.1, pose=AxisPose(37.4, 0))
        rejected(mount, command(mount, "late-track", "track"), "MOTION_REFUSED")
        rejected(mount, command(mount, "late-goto", "slew", target={"id": "fixed-field"}), "MOTION_REFUSED")
        assert b":Te#" not in port.sent and b":MS#" not in port.sent
        assert mount.command_status(NODE_ID, ACTOR, "late-track") is None
        assert mount.command_status(NODE_ID, ACTOR, "late-goto") is None
        clock.step(0.1, pose=AxisPose(25.0, 0))
        receipt, created = mount.command(ACTOR, command(mount, "inside-qualified-margin", "track"))
        assert created and receipt["wire_ack"]["controller_status"]["tracking"] and port.sent.count(b":Te#") == 1
        clock.step(0.1, pose=AxisPose(37.4, 0))
        mount.poll_motion()
        status = mount.status()
        assert status["tracking_event"]["reason"] == "TRACKING_TRAVEL_MARGIN"
        assert status["recovery_required"] and not status["tracking_window_active"]
        assert port.sent.count(b":Td#") == 1


@pytest.mark.parametrize(("failure", "reason"), [
    ("deadline", "TRACKING_WINDOW_EXPIRED"),
    ("open_limit", "TRACKING_INTERLOCK_OPEN"),
    ("lost_reference", "TRACKING_INTERLOCK_OPEN"),
    ("changed_side", "TRACKING_INTERLOCK_OPEN"),
    ("stale", "TRACKING_FEEDBACK_STALE"),
    ("monitor_gap", "TRACKING_MONITOR_GAP"),
    ("outside_margin", "TRACKING_TRAVEL_MARGIN"),
])
def test_local_tick_stops_without_http_and_requires_local_recovery(mounted, failure, reason):
    mount, clock, port, cuts = mounted
    request = command(mount, "tracked-once", "track")
    ack, created = mount.command(ACTOR, request)
    assert created
    for _ in range(2):
        clock.step(0.25)
        mount.poll_tracking()
    if failure == "deadline":
        for _ in range(10):
            assert mount.command(ACTOR, request) == (ack, False)
            clock.step(0.25)
            mount.poll_tracking()
    elif failure == "monitor_gap":
        clock.step(1)
        mount.poll_tracking()
    elif failure == "stale":
        for _ in range(3):
            clock.now += 0.25
            mount.poll_tracking()
    else:
        feedback = {
            "open_limit": {"limits_clear": False}, "lost_reference": {"reference_valid": False},
            "changed_side": {"pier_side": "west"}, "outside_margin": {"pose": AxisPose(0, -29.8)},
        }[failure]
        clock.step(0.25, **feedback)
        mount.poll_tracking()
    status = mount.status()
    rest = failure != "stale"
    assert status["tracking_event"] == {"reason": reason, "controller_idle_reported": True,
                                        "independent_rest_confirmed": rest, "inhibit_confirmed": None if rest else True}
    assert not status["tracking_window_active"] and status["recovery_required"]
    assert mount.command(ACTOR, request) == (ack, False)
    rejected(mount, command(mount, "blocked-new-start", "track"), "MOTION_RECOVERY_REQUIRED")
    assert port.sent.count(b":Te#") == port.sent.count(b":Td#") == 1
    assert cuts == ([] if rest else [reason])


def test_lost_serial_stop_triggers_independent_inhibit_once(mounted):
    mount, clock, port, cuts = mounted
    mount.command(ACTOR, command(mount, "track-before-timeout", "track"))
    port.responses[b":Td#"] = b""
    clock.step(0.25, limits_clear=False)
    mount.poll_tracking()
    status = mount.status()
    assert status["tracking_event"] == {
        "reason": "TRACKING_INTERLOCK_OPEN", "controller_idle_reported": False,
        "independent_rest_confirmed": False, "inhibit_confirmed": True,
    }
    mount.poll_tracking()
    assert cuts == ["TRACKING_INTERLOCK_OPEN"] and port.sent.count(b":Td#") == 1
    with pytest.raises(MotionConflict):
        mount.confirm_local_home(lambda _: True)


def test_lost_tracking_start_preserves_the_uncertain_admission_and_inhibits(mounted):
    mount, _, port, cuts = mounted
    port.responses[b":Te#"] = b""
    request = command(mount, "one-lost-tracking-start", "track")
    for _ in range(2):
        rejected(mount, request, "MOTION_OUTCOME_UNCERTAIN")
    assert cuts == ["MOTION_OUTCOME_UNCERTAIN"] and port.sent.count(b":Te#") == 1
    outcome = mount.command_status(NODE_ID, ACTOR, request["operation_id"])
    assert outcome["state"] == "outcome_uncertain" and outcome["receipt"] is None


def test_guarded_goto_rejects_meridian_flip_and_preserves_uncertain_wire_outcome(mounted):
    mount, _, port, cuts = mounted
    port.responses[b":MD#"] = b"1"
    rejected(mount, command(mount, "flip", "slew", target={"id": "across-pier"}), "MOTION_REFUSED")
    assert b":MS#" not in port.sent and cuts == []
    assert mount.command_status(NODE_ID, ACTOR, "flip") is None

    port.responses[b":MD#"] = b"0"
    port.responses[b":MS#"] = b""
    request = command(mount, "one-lost-goto", "slew", target={"id": "fixed-field"})
    for _ in range(2):
        rejected(mount, request, "MOTION_OUTCOME_UNCERTAIN")
    assert cuts == ["MOTION_OUTCOME_UNCERTAIN"] and port.sent.count(b":MS#") == 1
    outcome = mount.command_status(NODE_ID, ACTOR, request["operation_id"])
    assert outcome["state"] == "outcome_uncertain" and outcome["receipt"] is None
    assert mount.status()["slew_event"]["inhibit_confirmed"] is True


@pytest.mark.parametrize(("operation", "state_key", "prefix", "wire"), [
    ("track", "tracking", "TRACKING", b":Te#"), ("slew", "slew", "SLEW", b":MS#"),
])
def test_http_permission_does_not_extend_the_local_motion_window(tmp_path, mounted, monkeypatch,
                                                                operation, state_key, prefix, wire):
    monkeypatch.setattr(config, "LOCAL_MODE", True)
    monkeypatch.setenv("MOCK_MOUNT", "1")
    mount, clock, port, cuts = mounted
    captures = tmp_path / "captures"
    captures.mkdir()

    def authorize(request, _node, operation):
        actor = request.headers.get("X-Fixture-Actor")
        return ObservationAccess(actor, actor == ACTOR or actor == "reader" and operation == "read")

    wanda, app = create_fixture(captures, authorize=authorize, motion=mount)
    client = app.test_client()
    actor, reader = ({"X-Fixture-Actor": name} for name in (ACTOR, "reader"))
    fields = {"target": {"id": "fixed-field"}} if operation == "slew" else {}
    start = command(mount, "http-motion-window", operation, **fields)
    try:
        assert client.post(MOUNT_COMMANDS, json=start, headers=reader).status_code == 403
        assert client.post(MOUNT_COMMANDS, json=start, headers=actor).status_code == 201
        if operation == "slew":
            # The simulated first GoTo can cease slewing and continue tracking.
            port.responses[b":GU#"] = TRACKING
        for _ in range(12):
            assert client.post(MOUNT_COMMANDS, json=start, headers=actor).status_code == 200
            clock.step(0.25)
            mount.poll_motion()
        status = client.get(MOUNT_STATUS, headers=reader).get_json()["data"]
        assert status[f"{state_key}_event"]["reason"] == f"{prefix}_WINDOW_EXPIRED"
        assert status[f"{state_key}_window_active"] is False
        assert status["controller_status"]["tracking"] is False
        assert port.sent.count(wire) == port.sent.count(b":Td#") == 1 and not cuts
        port.responses[b":GU#"] = HOME
        mount.confirm_local_home(lambda _: True)
        new_start = command(mount, "new-local-recovery-start", "track")
        assert client.post(MOUNT_COMMANDS, json=new_start, headers=actor).status_code == 201
    finally:
        wanda.cleanup()
