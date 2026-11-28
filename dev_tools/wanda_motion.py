"""Local command and recovery harness for the simulated WANDA mount."""

from hashlib import sha256
import json
import sqlite3
from threading import RLock
from time import monotonic
from uuid import uuid4

from mount.equatorial_bench import AxisPose, EquatorialBench, MotionRefused
from mount.motion_journal import MotionJournal


class MotionConflict(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class SimulatedMountControl:
    """Serialize command effects and local interlocks against a simulated mount."""

    def __init__(self, envelope, *, slew_deg_s, ra_tracking_sign, clock=monotonic, journal_directory=None):
        self._mount = EquatorialBench(
            envelope["ra_range_deg"], envelope["dec_range_deg"],
            slew_deg_s=slew_deg_s, ra_tracking_sign=ra_tracking_sign,
        )
        calibration = json.dumps({
            "envelope": envelope, "slew_deg_s": slew_deg_s,
            "ra_tracking_sign": ra_tracking_sign, "provenance": "simulated",
        }, sort_keys=True, allow_nan=False).encode()
        self._calibration_revision = sha256(calibration).hexdigest()
        self._clock = clock
        self._last_sample = clock()
        self._lock = RLock()
        self._instance = uuid4().hex
        self._revision = 0
        self._receipts = {}
        self._journal = None if journal_directory is None else MotionJournal(journal_directory)
        if self._journal is not None:
            try:
                if self._journal.has_pending():
                    self._latch_uncertainty()
            except BaseException:
                self._journal.close()
                raise

    @property
    def has_command_journal(self):
        return self._journal is not None

    def close(self):
        with self._lock:
            if self._journal is not None:
                self._journal.close()

    def _latch_uncertainty(self):
        self._mount.trip_fault("MOTION_OUTCOME_UNCERTAIN")
        self._revision += 1

    def _advance_locked(self):
        now = self._clock()
        state = self._mount.state
        self._mount.advance(now - self._last_sample)
        self._last_sample = now
        if self._mount.state != state:
            self._revision += 1

    def _status_locked(self):
        return {
            **self._mount.status(),
            "calibration_revision": self._calibration_revision,
            "control_revision": f"{self._instance}:{self._revision}",
            "ra_range_deg": list(self._mount.ra_range_deg),
            "dec_range_deg": list(self._mount.dec_range_deg),
        }

    def status(self):
        with self._lock:
            self._advance_locked()
            return self._status_locked()

    def confirm_local_home(self):
        with self._lock:
            self._advance_locked()
            self._mount.confirm_local_home()
            if self._journal is not None:
                try:
                    self._journal.close_uncertain_after_home()
                except sqlite3.Error:
                    self._latch_uncertainty()
                    raise
            self._revision += 1

    def trip_local_fault(self, fault_code):
        with self._lock:
            self._advance_locked()
            self._mount.trip_fault(fault_code)
            self._revision += 1

    def acknowledge_local_recovery(self, *, power_available, limits_clear):
        with self._lock:
            self._advance_locked()
            self._mount.acknowledge_local_recovery(
                power_available=power_available, limits_clear=limits_clear,
            )
            self._revision += 1

    def _prior(self, key):
        if self._journal is not None:
            return self._journal.lookup(key)
        return self._receipts.get(key)

    def command_status(self, node, actor_ref, operation_id):
        """Read a retained command without attempting it."""
        with self._lock:
            entry = self._prior((node, actor_ref, operation_id))
            if entry is None:
                return None
            command, state, receipt = entry
            return {
                "schema": "wanda.motion-command-status/v1", "node_id": node, "operation_id": operation_id,
                "operation": json.loads(command)["operation"],
                "state": "outcome_uncertain" if state == "pending" else state, "receipt": receipt,
            }

    def command(self, actor_ref, command):
        """Return a receipt and whether this is the first accepted invocation."""
        key = (command["node_id"], actor_ref, command["operation_id"])
        fingerprint = json.dumps(command, sort_keys=True, allow_nan=False)
        with self._lock:
            self._advance_locked()
            prior = self._prior(key)
            if prior is not None:
                previous, state, receipt = prior
                if fingerprint != previous:
                    raise MotionConflict("MOTION_ID_CONFLICT", "Operation ID already used with another command")
                if state == "pending":
                    raise MotionConflict("MOTION_OUTCOME_UNCERTAIN", "The admitted motion needs local recovery")
                if state == "closed_unverified":
                    raise MotionConflict("MOTION_CLOSED_UNVERIFIED", "Local recovery closed the motion without a verified outcome")
                return receipt, False

            if command["calibration_revision"] != self._calibration_revision:
                raise MotionConflict("MOTION_CALIBRATION_CHANGED", "Read the current simulated calibration")
            instance, _, revision = command["control_revision"].partition(":")
            operation = command["operation"]
            seen_revision = int(revision)
            if instance != self._instance or seen_revision > self._revision or (
                operation != "stop" and seen_revision != self._revision
            ):
                raise MotionConflict("MOTION_STATE_CHANGED", "Read the current simulated control state")

            if self._journal is not None:
                if operation != "stop" and self._journal.has_pending():
                    raise MotionConflict("MOTION_RECOVERY_REQUIRED", "Local recovery and homing are required")
                try:
                    self._journal.admit(key, fingerprint)
                except sqlite3.Error:
                    self._latch_uncertainty()
                    raise
            try:
                if operation == "slew":
                    self._mount.slew_to(AxisPose(**command["target"]))
                elif operation == "track":
                    self._mount.start_tracking()
                elif operation == "stop":
                    self._mount.stop()
                else:
                    raise ValueError("Unknown simulated mount operation")
            except MotionRefused as error:
                if self._journal is not None:
                    try:
                        self._journal.discard_known_refusal(key)
                    except sqlite3.Error:
                        self._latch_uncertainty()
                        raise
                raise MotionConflict("MOTION_REFUSED", str(error)) from error
            except Exception as error:
                if self._journal is None:
                    raise
                self._latch_uncertainty()
                raise MotionConflict("MOTION_OUTCOME_UNCERTAIN", "The admitted motion needs local recovery") from error

            self._revision += 1
            receipt = {
                **self._status_locked(), "node_id": command["node_id"],
                "operation_id": command["operation_id"], "operation": operation,
            }
            if self._journal is None:
                self._receipts[key] = (fingerprint, "accepted", receipt)
            else:
                try:
                    self._journal.remember_acceptance(key, receipt)
                except sqlite3.Error as error:
                    self._latch_uncertainty()
                    raise MotionConflict("MOTION_OUTCOME_UNCERTAIN", "The admitted motion needs local recovery") from error
            return receipt, True
