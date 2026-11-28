"""Local command and recovery harness for the simulated WANDA mount."""

from hashlib import sha256
import json
from threading import RLock
from time import monotonic
from uuid import uuid4

from mount.equatorial_bench import AxisPose, EquatorialBench, MotionRefused


class MotionConflict(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class SimulatedMountControl:
    """Serialize command effects and local interlocks against a simulated mount."""

    def __init__(self, envelope, *, slew_deg_s, ra_tracking_sign, clock=monotonic):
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
            "ra_range_deg": self._mount.ra_range_deg,
            "dec_range_deg": self._mount.dec_range_deg,
        }

    def status(self):
        with self._lock:
            self._advance_locked()
            return self._status_locked()

    def confirm_local_home(self):
        with self._lock:
            self._advance_locked()
            self._mount.confirm_local_home()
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

    def command(self, actor_ref, command):
        """Return a receipt and whether this is the first accepted invocation."""
        key = (actor_ref, command["operation_id"])
        fingerprint = json.dumps(command, sort_keys=True, allow_nan=False)
        with self._lock:
            self._advance_locked()
            if key in self._receipts:
                previous, receipt = self._receipts[key]
                if fingerprint != previous:
                    raise MotionConflict("MOTION_ID_CONFLICT", "Operation ID already used with another command")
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
                raise MotionConflict("MOTION_REFUSED", str(error)) from error

            self._revision += 1
            receipt = {
                **self._status_locked(), "node_id": command["node_id"],
                "operation_id": command["operation_id"], "operation": operation,
            }
            self._receipts[key] = (fingerprint, receipt)
            return receipt, True
