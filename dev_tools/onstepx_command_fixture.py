"""Exercise protected WANDA motion admission over an emulated OnStepX port."""

from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
import json
import sqlite3
from threading import Lock
from uuid import uuid4

from dev_tools.motion_watchdog import WatchdogLink
from dev_tools.probe_onstepx import FIRMWARE_REFERENCE, stationary_gem_status
from dev_tools.tracking_window import TrackingWindow
from mount.motion_journal import MotionConflict, MotionJournal, retained_receipt, retained_status
from mount.onstepx_motion import ControllerRefused, ControllerUncertain, GoToTarget, OnStepXMotion
from utils.observation import OBSERVATION_ID, SHA256_HEX, manifest_bytes


def utc_now():
    return datetime.now(timezone.utc).isoformat()


class JournaledOnStepXFixture:
    """Own a simulated serial session and one private motion journal."""

    has_command_journal = True

    def __init__(self, controller, directory, *, node_id, targets, bench_revision, permit,
                 tracking=None, inhibit=None, watchdog=None):
        if (
            type(controller) is not OnStepXMotion or not callable(permit)
            or not isinstance(node_id, str) or not OBSERVATION_ID.fullmatch(node_id)
            or not isinstance(bench_revision, str) or not SHA256_HEX.fullmatch(bench_revision)
            or not isinstance(targets, dict) or not targets or any(
                not isinstance(key, str) or not OBSERVATION_ID.fullmatch(key) or type(target) is not GoToTarget
                for key, target in targets.items()
            )
        ):
            raise ValueError("Select the serial fixture, node, pinned bench revision, targets and local permit")
        if (tracking is not None or inhibit is not None or watchdog is not None) and (
            type(tracking) is not TrackingWindow or tracking.bench_revision != bench_revision
            or (watchdog is None and not callable(inhibit))
            or (watchdog is not None and (type(watchdog) is not WatchdogLink or inhibit is not None))
        ):
            raise ValueError("Select the tracking window for this bench and its independent simulated inhibit")
        self.node_id = node_id
        self._controller = controller
        self._targets = dict(targets)
        self._bench_revision = bench_revision
        self._permit = permit
        self._tracking = tracking
        self._inhibit = inhibit
        self._watchdog = watchdog
        self._active_motion = None
        self._motion_events = {"track": None, "slew": None}
        self._calibration = sha256(manifest_bytes({
            "protocol_reference": FIRMWARE_REFERENCE, "bench_revision": bench_revision,
            "targets": {key: asdict(value) for key, value in self._targets.items()},
            **({"motion_window": tracking.configuration(), "goto_same_pier_side": True} if tracking is not None else {}),
            **({"independent_watchdog": True} if watchdog is not None else {}),
        })).hexdigest()
        self._lock = Lock()
        self._instance = uuid4().hex
        self._revision = 0
        self._last_readback = None
        self._armed = False
        self._fault = None
        self._journal = MotionJournal(directory)

    def close(self):
        with self._lock:
            if self._active_motion is not None:
                self._stop_guarded_motion(f"{self._motion_prefix()}_OWNER_CLOSED")
            self._journal.close()

    def _motion_prefix(self):
        return "SLEW" if self._active_motion == "slew" else "TRACKING"

    def _clear_window(self):
        self._tracking.cancel()
        self._active_motion = None

    def _finish_guard_stop(self, idle, *, reason=None):
        operation = self._active_motion
        prefix = self._motion_prefix()
        rest = idle and self._tracking.confirm_rest()
        self._clear_window()
        inhibited = None
        watchdog_idle = None
        if not rest and reason is None:
            reason = f"{prefix}_STOP_UNVERIFIED"
        if self._watchdog is not None:
            if rest:
                watchdog_idle = self._watchdog.confirm_idle()
                if not watchdog_idle and reason is None:
                    reason = f"{prefix}_WATCHDOG_UNAVAILABLE"
            else:
                self._watchdog.trip()
        elif not rest:
            try:
                inhibited = self._inhibit(reason) is True
            except Exception:
                inhibited = False
        if reason is None:
            return
        event = {"reason": reason, "controller_idle_reported": idle, "independent_rest_confirmed": rest,
                 "inhibit_confirmed": inhibited}
        if self._watchdog is not None:
            event["watchdog_idle_acknowledged"] = watchdog_idle
        self._motion_events[operation] = event
        self._fence(reason)

    def _stop_guarded_motion(self, reason):
        try:
            ack = self._controller.stop()
        except ControllerUncertain:
            self._finish_guard_stop(False, reason=reason)
        else:
            self._last_readback = ack["controller_status"]
            self._finish_guard_stop(ack["controller_idle_reported"], reason=reason)

    def poll_motion(self):
        """Tick the local GoTo or tracking monitor independently of the HTTP caller."""
        with self._lock:
            if self._active_motion is not None:
                prefix = self._motion_prefix()
                reason = self._fault or self._tracking.poll(event_prefix=prefix)
                if reason is None and self._watchdog is not None and not self._watchdog.keepalive():
                    reason = f"{prefix}_WATCHDOG_UNAVAILABLE"
                if reason:
                    self._stop_guarded_motion(reason)

    def poll_tracking(self):
        self.poll_motion()

    def _fence(self, code):
        self._armed = False
        self._fault = code
        self._revision += 1

    def _readback(self):
        try:
            readback = self._controller.status()
        except ControllerUncertain:
            if self._fault is None:
                self._fence("MOTION_TRANSPORT_UNAVAILABLE")
            return None
        if readback != self._last_readback:
            self._last_readback = readback
            self._revision += 1
        if self._fault is None and (readback["error_code"] or readback["geometry"] != "gem"):
            self._fence("MOTION_CONTROLLER_FAULT")
        return readback

    def status(self):
        with self._lock:
            readback = self._readback()
            return {
                "schema": "wanda.serial-mount-fixture-status/v1", "provenance": "simulated",
                "calibration_revision": self._calibration, "control_revision": f"{self._instance}:{self._revision}",
                "targets": sorted(self._targets), "controller_status": readback,
                "locally_armed": self._armed, "recovery_required": self._journal.has_pending() or self._fault is not None,
                "fault": self._fault,
                **({"tracking_window_active": self._active_motion == "track", "tracking_event": self._motion_events["track"],
                    "slew_window_active": self._active_motion == "slew", "slew_event": self._motion_events["slew"]}
                   if self._tracking is not None else {}),
            }

    def confirm_local_home(self, verify):
        """Close uncertain admissions after a fresh local rest, limits and home check."""
        with self._lock:
            readback = self._readback()
            if (
                self._active_motion is not None
                or readback is None or not readback["at_home"] or readback["park"] != "unparked"
                or not stationary_gem_status(readback["status_reply"]) or verify(readback) is not True
            ):
                raise MotionConflict("MOTION_RECOVERY_REQUIRED", "Local rest, limits and independent home need confirmation")
            self._journal.close_uncertain_after_home()
            self._fault = None
            self._armed = True
            self._revision += 1

    def command_status(self, node_id, actor, operation_id):
        if node_id != self.node_id:
            return None
        with self._lock:
            return retained_status(self._journal.lookup((node_id, actor, operation_id)), node_id, operation_id)

    def _arm_window(self, operation, side):
        if not self._tracking.arm(side):
            return False
        if self._watchdog is not None and not self._watchdog.arm():
            self._clear_window()
            return False
        self._active_motion = operation
        return True

    def _arm_slew(self, target, side):
        return target.pier_side == side and self._arm_window("slew", side)

    def _apply(self, command, target):
        operation = command["operation"]
        if operation == "slew":
            return self._controller.goto(
                target, permits=lambda candidate, side: self._permit(command, candidate, side),
                final_permit=self._arm_slew if self._tracking is not None else None,
            )
        if operation == "track":
            return self._controller.start_sidereal(
                permits=lambda side: self._permit(command, None, side),
                final_permit=(lambda side: self._arm_window("track", side)) if self._tracking is not None else None,
            )
        return self._controller.stop()

    def command(self, actor, command):
        operation, operation_id = command["operation"], command["operation_id"]
        if command["node_id"] != self.node_id or operation not in ("slew", "track", "stop"):
            raise MotionConflict("MOTION_REFUSED", "Select a motion operation on the owning node")
        key = (self.node_id, actor, operation_id)
        fingerprint = json.dumps(command, sort_keys=True, allow_nan=False)
        with self._lock:
            prior = self._journal.lookup(key)
            if prior is not None:
                return retained_receipt(prior, fingerprint), False
            if command["calibration_revision"] != self._calibration:
                raise MotionConflict("MOTION_CALIBRATION_CHANGED", "Read the current selected targets and calibration")
            if self._readback() is None:
                raise MotionConflict("MOTION_TRANSPORT_UNAVAILABLE", "Local controller observation is required")
            if operation != "stop" and (not self._armed or self._journal.has_pending()):
                raise MotionConflict("MOTION_RECOVERY_REQUIRED", "A local home and permit are required")
            if operation != "stop" and self._active_motion is not None:
                raise MotionConflict("MOTION_REFUSED", "Stop the active motion window before issuing more motion")
            instance, _, sequence = command["control_revision"].partition(":")
            if (instance != self._instance or int(sequence) > self._revision
                    or (operation != "stop" and int(sequence) != self._revision)):
                raise MotionConflict("MOTION_STATE_CHANGED", "Read the current controller state")
            target = self._targets.get(command["target"]["id"]) if operation == "slew" else None
            if operation == "slew" and target is None:
                raise MotionConflict("MOTION_REFUSED", "Select a locally vetted target ID")
            command_digest = sha256(manifest_bytes(command)).hexdigest()
            self._journal.admit(key, fingerprint)
            try:
                started = utc_now()
                ack = self._apply(command, target)
                replied = utc_now()
                if operation == "stop" and self._active_motion is not None:
                    self._finish_guard_stop(ack["controller_idle_reported"])
                self._last_readback = ack["controller_status"]
                self._revision += 1
                receipt = {
                    "schema": "wanda.serial-motion-fixture-receipt/v1", "provenance": "simulated",
                    "node_id": self.node_id, "operation_id": operation_id, "operation": operation, "state": "accepted",
                    "command_sha256": command_digest, "bench_revision": self._bench_revision,
                    "wire_interval_utc": [started, replied],
                    "wire_ack": ack,
                }
                self._journal.remember_acceptance(key, receipt)
            except ControllerRefused as error:
                try:
                    self._journal.discard_known_refusal(key)
                except sqlite3.Error:
                    self._fence("MOTION_OUTCOME_UNCERTAIN")
                    raise
                raise MotionConflict("MOTION_REFUSED", str(error)) from error
            except Exception as error:
                if self._active_motion is not None:
                    self._stop_guarded_motion("MOTION_OUTCOME_UNCERTAIN")
                else:
                    self._fence("MOTION_OUTCOME_UNCERTAIN")
                raise MotionConflict("MOTION_OUTCOME_UNCERTAIN", "The admitted motion needs local recovery") from error
            return receipt, True
