"""Exercise protected WANDA motion admission over an emulated OnStepX port."""

from dataclasses import asdict
from hashlib import sha256
import json
import sqlite3
from threading import Lock
from uuid import uuid4

from dev_tools.probe_onstepx import FIRMWARE_REFERENCE, stationary_gem_status
from mount.motion_journal import MotionConflict, MotionJournal, retained_receipt, retained_status
from mount.onstepx_motion import ControllerRefused, ControllerUncertain, GoToTarget, OnStepXMotion
from utils.observation import OBSERVATION_ID, SHA256_HEX, manifest_bytes


class JournaledOnStepXFixture:
    """Own a simulated serial session and one private motion journal."""

    has_command_journal = True

    def __init__(self, controller, directory, *, node_id, targets, bench_revision, permit):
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
        self.node_id = node_id
        self._controller = controller
        self._targets = dict(targets)
        self._permit = permit
        self._calibration = sha256(manifest_bytes({
            "protocol_reference": FIRMWARE_REFERENCE, "bench_revision": bench_revision,
            "targets": {key: asdict(value) for key, value in self._targets.items()},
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
            self._journal.close()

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
            }

    def confirm_local_home(self, verify):
        """Close uncertain admissions after a fresh local rest, limits and home check."""
        with self._lock:
            readback = self._readback()
            if (
                readback is None or not readback["at_home"] or readback["park"] != "unparked"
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

    def _apply(self, command, target):
        operation = command["operation"]
        if operation == "slew":
            return self._controller.goto(target, permits=lambda candidate, side: self._permit(command, candidate, side))
        if operation == "track":
            return self._controller.start_sidereal(permits=lambda side: self._permit(command, None, side))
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
            instance, _, sequence = command["control_revision"].partition(":")
            if (instance != self._instance or int(sequence) > self._revision
                    or (operation != "stop" and int(sequence) != self._revision)):
                raise MotionConflict("MOTION_STATE_CHANGED", "Read the current controller state")
            target = self._targets.get(command["target"]["id"]) if operation == "slew" else None
            if operation == "slew" and target is None:
                raise MotionConflict("MOTION_REFUSED", "Select a locally vetted target ID")
            self._journal.admit(key, fingerprint)
            try:
                ack = self._apply(command, target)
                self._last_readback = ack["controller_status"]
                self._revision += 1
                receipt = {
                    "schema": "wanda.serial-motion-fixture-receipt/v1", "provenance": "simulated",
                    "node_id": self.node_id, "operation_id": operation_id, "operation": operation, "state": "accepted",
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
                self._fence("MOTION_OUTCOME_UNCERTAIN")
                raise MotionConflict("MOTION_OUTCOME_UNCERTAIN", "The admitted motion needs local recovery") from error
            return receipt, True
