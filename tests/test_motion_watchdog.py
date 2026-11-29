from contextlib import closing
from dataclasses import replace
import json
from select import select
import signal
import socket
import subprocess
import sys
from threading import Thread
from time import monotonic, sleep

import pytest

from dev_tools.motion_watchdog import WatchdogLink, run_watchdog
from dev_tools.onstepx_command_fixture import JournaledOnStepXFixture
from dev_tools.wanda_observation import NODE_ID
from mount.bench_review import review_bench
from mount.motion_journal import MotionConflict
from mount.onstepx_motion import OnStepXMotion
from tests.test_motion_journal import ACTOR, command
from tests.test_mount_axis_calibration import trial as calibration_inputs
from tests.test_mount_bench_review import selection
from tests.test_onstepx_command_fixture import FixturePort
from tests.test_onstepx_motion import FIRMWARE, TARGET
from tests.test_onstepx_tracking_window import BenchClock, guarded
from utils.observation import manifest_bytes


WATCHDOG_PROCESS = """
import json
import os
from pathlib import Path
from socket import socket
import sys
from time import monotonic

from dev_tools.motion_watchdog import run_watchdog

with socket(fileno=int(sys.argv[1])) as channel:
    def cut(reason):
        Path(sys.argv[2]).write_text(json.dumps({'reason': reason, 'who': os.getpid(), 'at': monotonic()}))

    run_watchdog(channel, cut, keepalive_timeout_s=0.8, run_limit_s=5.0)
"""


OWNER_PROCESS = """
from dataclasses import replace
import json
from pathlib import Path
from socket import socket
import sys
from time import monotonic, sleep

from dev_tools.motion_watchdog import WatchdogLink
from dev_tools.onstepx_command_fixture import JournaledOnStepXFixture
from dev_tools.wanda_observation import NODE_ID
from mount.onstepx_motion import OnStepXMotion
from tests.test_motion_journal import ACTOR, command
from tests.test_onstepx_command_fixture import FixturePort
from tests.test_onstepx_motion import FIRMWARE, TARGET
from tests.test_onstepx_tracking_window import BenchClock, guarded

root = Path(sys.argv[2])
channel = socket(fileno=int(sys.argv[1]))
port = FixturePort()
port.responses[b':MD#'] = b'0'
guard = guarded((root / 'bench.json').read_bytes(), BenchClock())
mount = JournaledOnStepXFixture(OnStepXMotion(port, FIRMWARE, timeout=0.05), root / 'journal',
    node_id=NODE_ID, targets={'fixed-field': replace(TARGET, pier_side='east')},
    bench_revision=guard.bench_revision, permit=lambda *_: True,
    tracking=guard, watchdog=WatchdogLink(channel, timeout_s=0.25))
mount.confirm_local_home(lambda _: True)
operation = sys.argv[3]
fields = {'target': {'id': 'fixed-field'}} if operation == 'slew' else {}
ack, created = mount.command(ACTOR, command(mount, 'guarded-start', operation, **fields))
status_key, wire = ('goto_active', b':MS#') if operation == 'slew' else ('tracking', b':Te#')
assert created and ack['wire_ack']['controller_status'][status_key] and port.sent.count(wire) == 1
print(json.dumps({'controller_motion': operation, 'at': monotonic()}), flush=True)
sleep(15)
"""


@pytest.mark.parametrize(("interruption", "expected"), [(signal.SIGKILL, "owner_disconnected"),
                                                            (signal.SIGSTOP, "keepalive_timeout")])
@pytest.mark.parametrize("operation", ["track", "slew"])
def test_independent_process_cuts_admitted_serial_motion(tmp_path, selection, interruption, expected, operation):
    (tmp_path / "bench.json").write_bytes(manifest_bytes(review_bench(tmp_path, selection)))
    output = tmp_path / "inhibit.json"
    control, reader = socket.socketpair()
    with control, reader:
        watcher = subprocess.Popen([sys.executable, "-c", WATCHDOG_PROCESS, str(reader.fileno()), str(output)],
                                   pass_fds=(reader.fileno(),), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        reader.close()
        try:
            owner = subprocess.Popen([sys.executable, "-c", OWNER_PROCESS, str(control.fileno()), str(tmp_path), operation],
                                     pass_fds=(control.fileno(),), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            control.close()
            try:
                assert select([owner.stdout], [], [], 6)[0], "WANDA did not acknowledge the emulated motion command"
                ready_line = owner.stdout.readline()
                assert ready_line, owner.communicate(timeout=2)[1].decode()
                observed = json.loads(ready_line)
                assert observed["controller_motion"] == operation
                owner.send_signal(interruption)
                _, stderr = watcher.communicate(timeout=5)
                assert watcher.returncode == 0, stderr.decode()
                cut = json.loads(output.read_bytes())
                assert cut["reason"] == expected and cut["who"] == watcher.pid != owner.pid
                assert cut["at"] >= observed["at"]
                if interruption == signal.SIGSTOP:
                    assert owner.poll() is None
            finally:
                if owner.poll() is None:
                    owner.kill()
                owner.communicate(timeout=3)
        finally:
            if watcher.poll() is None:
                watcher.kill()
            watcher.communicate(timeout=3)


@pytest.mark.parametrize(("operation", "wire"), [("track", b":Te#"), ("slew", b":MS#")])
def test_bridge_disconnection_before_admission_cannot_start_motion(tmp_path, selection, operation, wire):
    raw = manifest_bytes(review_bench(tmp_path, selection))
    window, port = guarded(raw, BenchClock()), FixturePort()
    port.responses[b":MD#"] = b"0"
    owner, receiver = socket.socketpair()
    receiver.close()
    with owner, closing(JournaledOnStepXFixture(
        OnStepXMotion(port, FIRMWARE, timeout=0.05), tmp_path / "journal", node_id=NODE_ID,
        targets={"fixed-field": replace(TARGET, pier_side="east")},
        bench_revision=window.bench_revision, permit=lambda *_: True,
        tracking=window, watchdog=WatchdogLink(owner, timeout_s=0.1),
    )) as mount:
        mount.confirm_local_home(lambda _: True)
        fields = {"target": {"id": "fixed-field"}} if operation == "slew" else {}
        request = command(mount, "missing-watchdog", operation, **fields)
        with pytest.raises(MotionConflict) as refused:
            mount.command(ACTOR, request)
        assert refused.value.code == "MOTION_REFUSED" and wire not in port.sent
        assert mount.command_status(NODE_ID, ACTOR, "missing-watchdog") is None and not window.active


@pytest.mark.parametrize(("ending", "expect_cut"), [
    ("independently_still", False), ("still_moving", True), ("stale_rest", True), ("automatic_stop", True),
])
def test_watchdog_requires_new_independent_rest_even_when_controller_reports_idle(tmp_path, selection, ending, expect_cut):
    raw = manifest_bytes(review_bench(tmp_path, selection))
    clock, port = BenchClock(), FixturePort()
    window = guarded(raw, clock)
    output = tmp_path / "inhibit.json"
    owner, reader = socket.socketpair()
    with owner, reader:
        watcher = subprocess.Popen([sys.executable, "-c", WATCHDOG_PROCESS, str(reader.fileno()), str(output)],
                                   pass_fds=(reader.fileno(),), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        reader.close()
        try:
            with closing(JournaledOnStepXFixture(
                OnStepXMotion(port, FIRMWARE, timeout=0.05), tmp_path / "journal", node_id=NODE_ID,
                targets={"fixed-field": replace(TARGET, pier_side="east")},
                bench_revision=window.bench_revision, permit=lambda *_: True,
                tracking=window, watchdog=WatchdogLink(owner, timeout_s=0.45),
            )) as mount:
                mount.confirm_local_home(lambda _: True)
                mount.command(ACTOR, command(mount, "track-before-stop", "track"))
                if ending == "automatic_stop":
                    clock.step(0.2, limits_clear=False, at_rest=False)
                    mount.poll_motion()
                    reason = "TRACKING_INTERLOCK_OPEN"
                else:
                    if ending == "stale_rest":
                        clock.now += 0.2
                    else:
                        clock.step(0.2, at_rest=not expect_cut)
                    request = command(mount, "operator-stop", "stop")
                    ack, created = mount.command(ACTOR, request)
                    assert created and ack["wire_ack"]["controller_idle_reported"]
                    assert mount.command(ACTOR, request) == (ack, False)
                    reason = "TRACKING_STOP_UNVERIFIED"
                status = mount.status()
                assert not status["tracking_window_active"] and port.sent.count(b":Td#") == 1
                if expect_cut:
                    assert status["recovery_required"] and status["tracking_event"] == {
                        "reason": reason, "controller_idle_reported": True, "independent_rest_confirmed": False,
                        "inhibit_confirmed": None, "watchdog_idle_acknowledged": None,
                    }
                else:
                    assert not status["recovery_required"] and status["tracking_event"] is None
            owner.close()
            _, stderr = watcher.communicate(timeout=4)
            assert watcher.returncode == 0, stderr.decode()
            if expect_cut:
                cut = json.loads(output.read_bytes())
                assert cut["reason"] == "owner_stop_unverified" and cut["who"] == watcher.pid
            else:
                assert not output.exists()
        finally:
            if watcher.poll() is None:
                watcher.kill()
            watcher.communicate(timeout=3)


@pytest.mark.parametrize(("ending", "expected"), [("hard_limit", "run_limit"),
                                                 ("verified_idle", None), ("unknown_stop", "owner_stop_unverified")])
def test_watchdog_lease_has_a_hard_limit_and_distinguishes_stop_confirmations(ending, expected):
    owner, receiver = socket.socketpair()
    reasons = []
    with owner, receiver:
        def listen():
            with receiver:
                run_watchdog(receiver, reasons.append, keepalive_timeout_s=0.6, run_limit_s=0.9)

        listener = Thread(target=listen, daemon=True)
        listener.start()
        link = WatchdogLink(owner, timeout_s=0.3)
        try:
            assert link.arm()
            if ending == "verified_idle":
                assert link.confirm_idle()
                owner.close()
            elif ending == "unknown_stop":
                link.trip()
            else:
                cutoff = monotonic() + 3
                while monotonic() < cutoff and link.keepalive():
                    sleep(0.06)
        finally:
            owner.close()
            listener.join(timeout=3)
        assert not listener.is_alive()
        assert reasons == ([] if expected is None else [expected])
