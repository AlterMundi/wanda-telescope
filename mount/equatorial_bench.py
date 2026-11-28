"""Deterministic two-axis bench model with no hardware or clock I/O."""

from dataclasses import dataclass
import math
from sys import float_info


SIDEREAL_RATE_DEG_S = 360 / 86_164.0989


def finite_number(value):
    return type(value) in (int, float) and -float_info.max <= value <= float_info.max


@dataclass(frozen=True)
class AxisPose:
    """Mechanical axis angles in degrees relative to confirmed home."""

    ra_deg: float
    dec_deg: float


HOME = AxisPose(0.0, 0.0)


class MotionRefused(ValueError):
    """The requested transition would exceed the bench operating rules."""


class EquatorialBench:
    """Simulate synchronized axis motion and stop/recovery semantics.

    The limits are hypothetical mechanical travel. The model has no trajectory
    planner for obstacles, pier flips, inertia, encoders or astronomical GoTo.
    """

    def __init__(self, ra_range_deg, dec_range_deg, *, slew_deg_s, ra_tracking_sign):
        self.ra_range_deg = self._axis_limits(ra_range_deg)
        self.dec_range_deg = self._axis_limits(dec_range_deg)
        if not finite_number(slew_deg_s) or slew_deg_s <= 0:
            raise ValueError("Slew rate must be finite and positive")
        if type(ra_tracking_sign) is not int or ra_tracking_sign not in (-1, 1):
            raise ValueError("Select an explicit mechanical RA tracking sign")
        self.slew_deg_s = slew_deg_s
        self.tracking_rate_deg_s = SIDEREAL_RATE_DEG_S * ra_tracking_sign
        self.state = "unhomed"
        self.position = None
        self.fault_code = None
        self._slew = None

    @staticmethod
    def _axis_limits(bounds):
        lower, upper = bounds
        if not finite_number(lower) or not finite_number(upper) or not lower < 0 < upper:
            raise ValueError("Axis limits must be finite and enclose home")
        if lower < -360 or upper > 360:
            raise ValueError("Bench axis limits must be within one turn of home")
        return lower, upper

    def confirm_local_home(self):
        """Supply a simulated local, confirmed reference after the axes are still."""
        if self.state not in ("unhomed", "ready"):
            raise MotionRefused("Stop movement and clear any fault before confirming home")
        self.position = HOME
        self.state = "ready"

    def slew_to(self, goal: AxisPose):
        if self.state != "ready":
            raise MotionRefused("A slew requires an idle, referenced mount")
        if not (
            finite_number(goal.ra_deg) and finite_number(goal.dec_deg)
            and self.ra_range_deg[0] <= goal.ra_deg <= self.ra_range_deg[1]
            and self.dec_range_deg[0] <= goal.dec_deg <= self.dec_range_deg[1]
        ):
            raise MotionRefused("Target is outside the simulated mechanical travel")

        start = self.position
        distance = max(abs(goal.ra_deg - start.ra_deg), abs(goal.dec_deg - start.dec_deg))
        if distance:
            duration = distance / self.slew_deg_s
            if not math.isfinite(duration) or duration <= 0:
                raise MotionRefused("Slew duration cannot be represented by the bench clock")
            self._slew = (start, goal, duration, 0.0)
            self.state = "slewing"

    def start_tracking(self):
        if self.state != "ready":
            raise MotionRefused("Tracking requires an idle, referenced mount")
        limit = self._tracking_limit()
        if (limit - self.position.ra_deg) * self.tracking_rate_deg_s <= 0:
            raise MotionRefused("The RA axis has no remaining travel in the tracking direction")
        self.state = "tracking"

    def stop(self):
        """Stop motion at its current modeled position, without clearing a fault."""
        if self.state in ("slewing", "tracking"):
            self._slew = None
            self.state = "ready"

    def trip_fault(self, fault_code):
        """Supply a simulated local interlock event and invalidate the reference."""
        if not isinstance(fault_code, str) or not fault_code:
            raise ValueError("A simulated interlock event requires a fault code")
        if self.state == "fault":
            return
        self._slew = None
        self.fault_code = fault_code
        self.state = "fault"

    def acknowledge_local_recovery(self, *, power_available, limits_clear):
        """Clear the qualifier after local checks, with homing still required."""
        if self.state != "fault" or power_available is not True or limits_clear is not True:
            raise MotionRefused("Local recovery requires a fault, power and clear limits")
        self.position = None
        self.fault_code = None
        self.state = "unhomed"

    def _tracking_limit(self):
        return self.ra_range_deg[1 if self.tracking_rate_deg_s > 0 else 0]

    def advance(self, seconds):
        """Advance model time and stop at travel limits even across a long step."""
        if not finite_number(seconds) or seconds < 0:
            raise ValueError("Model time must advance by a finite nonnegative duration")
        if self.state == "slewing":
            start, goal, duration, elapsed = self._slew
            elapsed += seconds
            if elapsed >= duration:
                self.position = goal
                self.stop()
                return
            fraction = elapsed / duration
            self.position = AxisPose(
                start.ra_deg + (goal.ra_deg - start.ra_deg) * fraction,
                start.dec_deg + (goal.dec_deg - start.dec_deg) * fraction,
            )
            self._slew = (start, goal, duration, elapsed)
        elif self.state == "tracking":
            limit = self._tracking_limit()
            travel = self.tracking_rate_deg_s * seconds
            remaining = limit - self.position.ra_deg
            if abs(travel) >= abs(remaining):
                self.position = AxisPose(limit, self.position.dec_deg)
                self.trip_fault("RA_TRAVEL_LIMIT")
            else:
                self.position = AxisPose(self.position.ra_deg + travel, self.position.dec_deg)

    def status(self):
        """Return a readback with explicit simulation and reference validity."""
        return {
            "schema": "wanda.equatorial-bench/v1",
            "provenance": "simulated",
            "state": self.state,
            "reference_valid": self.state in ("ready", "slewing", "tracking"),
            "position": None if self.position is None else {
                "ra_deg": self.position.ra_deg, "dec_deg": self.position.dec_deg,
            },
            "fault": self.fault_code,
        }
