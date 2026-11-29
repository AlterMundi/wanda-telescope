"""Rehearse bounded mount motion using separate mechanical feedback."""

from dataclasses import dataclass
from hashlib import sha256

from dev_tools.export_pi_observation import load_object
from mount.bench_review import AXES, SIDES, mechanical_range
from mount.equatorial_bench import AxisPose, finite_number
from mount.onstepx_evidence import numeric_axes


def stop_allowance(report, name, cap, stop_time):
    if "watchdog_stop_bounds" not in report:
        return cap * stop_time
    evidence = report["watchdog_stop_bounds"]
    if not isinstance(evidence, dict) or set(evidence) != set(AXES) or not isinstance(evidence[name], dict):
        raise ValueError("Select independent stop bounds for both mount axes")
    excursion, observed_time = (evidence[name].get(key) for key in ("excursion_upper_deg", "fault_to_rest_upper_s"))
    if not all(finite_number(value) and value >= 0 for value in (excursion, observed_time)):
        raise ValueError("The watched stop needs finite, nonnegative travel and elapsed time")
    return max(excursion, cap * max(stop_time, observed_time))


@dataclass(frozen=True)
class TrackingSample:
    """Independent fixture observations stamped on the local monotonic clock."""

    sampled_at: float
    pier_side: str
    pose: AxisPose
    reference_valid: bool
    limits_clear: bool
    inhibit_ready: bool
    at_rest: bool = False


class TrackingWindow:
    """Guard one simulator motion run without extending it on HTTP activity."""

    def __init__(self, bench, *, read_sample, clock, duration_s, max_sample_age_s,
                 max_check_gap_s, max_stop_s, uncertainty_deg, read_rest_sample=None):
        report = load_object(bench, "Tracking bench report")
        if (report.get("schema") != "wanda.mount-bench-review/v1" or report.get("input_provenance") != "simulated"
                or report.get("bench_review_pass") is not True):
            raise ValueError("Select passing simulated bench evidence")
        if (not callable(read_sample) or not callable(clock)
                or (read_rest_sample is not None and not callable(read_rest_sample)) or any(
            not finite_number(value) or value <= 0 for value in (duration_s, max_sample_age_s, max_check_gap_s, max_stop_s)
        )):
            raise ValueError("Select finite positive tracking, sample, check and stop times")
        uncertainty = dict(numeric_axes(uncertainty_deg, AXES, "position uncertainty"))
        if min(uncertainty.values()) < 0:
            raise ValueError("Position uncertainty must be nonnegative")
        self._bounds = {}
        self._sides = set(SIDES)
        for name in AXES:
            axis = report["axes"][name]
            bounds = mechanical_range(axis["requested_deg"], f"requested {name}")
            allowed = axis["calibrated_by_pier_side_deg"]
            self._sides.intersection_update(side for side in allowed if allowed[side] is not None)
            cap, screened = axis["requested_speed_cap_deg_s"], axis["stop_screen_speed_deg_s"]
            if not finite_number(cap) or not finite_number(screened) or not 0 < cap <= screened:
                raise ValueError("Use positive speed caps covered by the selected stop tests")
            margin = uncertainty[name] + cap * (max_sample_age_s + max_check_gap_s) + stop_allowance(report, name, cap, max_stop_s)
            if not finite_number(margin) or bounds[0] + margin >= bounds[1] - margin:
                raise ValueError("Tracking reaction and position uncertainty leave no operating window")
            self._bounds[name] = bounds[0] + margin, bounds[1] - margin
        if not self._sides:
            raise ValueError("Select a pier side covered by both axis models")
        self.bench_revision = sha256(bench).hexdigest()
        self._settings = {
            "duration_s": duration_s, "max_sample_age_s": max_sample_age_s, "max_check_gap_s": max_check_gap_s,
            "max_stop_s": max_stop_s, "uncertainty_deg": uncertainty,
        }
        self._sample = read_sample
        self._rest_sample = read_sample if read_rest_sample is None else read_rest_sample
        self._clock = clock
        self.cancel()

    @property
    def active(self):
        return self._deadline is not None

    def configuration(self):
        return {**self._settings, "uncertainty_deg": dict(self._settings["uncertainty_deg"]),
                "guarded_ranges_deg": {name: list(bounds) for name, bounds in self._bounds.items()}}

    def cancel(self):
        self._side = self._deadline = self._checked_at = self._sample_at = None

    def _feedback_fault(self, now, side):
        try:
            sample = self._sample()
        except Exception:
            return "FEEDBACK_UNAVAILABLE"
        if type(sample) is not TrackingSample or type(sample.pose) is not AxisPose or not finite_number(sample.sampled_at):
            return "FEEDBACK_UNAVAILABLE"
        if (
            not 0 <= now - sample.sampled_at <= self._settings["max_sample_age_s"]
            or (self._sample_at is not None and sample.sampled_at < self._sample_at)
        ):
            return "FEEDBACK_STALE"
        if (sample.pier_side != side or sample.reference_valid is not True or sample.limits_clear is not True
                or sample.inhibit_ready is not True):
            return "INTERLOCK_OPEN"
        for axis, angle in zip(AXES, (sample.pose.ra_deg, sample.pose.dec_deg)):
            lower, upper = self._bounds[axis]
            if not finite_number(angle) or not lower <= angle <= upper:
                return "TRAVEL_MARGIN"
        self._sample_at = sample.sampled_at
        return None

    def arm(self, side):
        now = self._clock()
        if self.active or side not in self._sides or not finite_number(now):
            return False
        deadline = now + self._settings["duration_s"]
        if not finite_number(deadline) or deadline <= now or self._feedback_fault(now, side):
            return False
        self._side, self._checked_at, self._deadline = side, now, deadline
        return True

    def poll(self, *, event_prefix="TRACKING"):
        """Return a stop reason when the local owner can no longer permit motion."""
        if not self.active:
            return None
        now = self._clock()
        if not finite_number(now) or not 0 <= now - self._checked_at <= self._settings["max_check_gap_s"]:
            return f"{event_prefix}_MONITOR_GAP"
        if now >= self._deadline:
            return f"{event_prefix}_WINDOW_EXPIRED"
        self._checked_at = now
        fault = self._feedback_fault(now, self._side)
        return f"{event_prefix}_{fault}" if fault else None

    def confirm_rest(self):
        """Require a new independent rest observation after controller idle readback."""
        try:
            after_readback = self._clock()
            sample = self._rest_sample()
            observed_at = self._clock()
        except Exception:
            return False
        return (
            self.active and type(sample) is TrackingSample and sample.at_rest is True
            and type(sample.pose) is AxisPose and finite_number(sample.pose.ra_deg) and finite_number(sample.pose.dec_deg)
            and all(map(finite_number, (after_readback, sample.sampled_at, observed_at)))
            and after_readback < sample.sampled_at <= observed_at
            and observed_at - after_readback <= self._settings["max_sample_age_s"]
        )
