"""Bracket Raspberry Pi capture timestamps with local read-only clock checks."""

from datetime import datetime, timedelta
from subprocess import DEVNULL, PIPE, TimeoutExpired, run
import time

from dev_tools.export_pi_observation import UNIX_EPOCH


TIMEDATECTL = ("/usr/bin/timedatectl", "show", "--property=NTPSynchronized", "--value")


def ntp_synchronized():
    try:
        result = run(TIMEDATECTL, stdin=DEVNULL, stdout=PIPE, stderr=DEVNULL, timeout=3, check=False)
    except (OSError, TimeoutExpired):
        return None
    if result.returncode == 0:
        return {b"yes": True, b"no": False}.get(result.stdout.strip())
    return None


def sample_clock(*, before_capture):
    if before_capture:
        synchronized = ntp_synchronized()
    try:
        before = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
        utc = time.time_ns()
        after = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError):
        return None
    if not before_capture:
        synchronized = ntp_synchronized()
    return {"boottime_before_ns": before, "realtime_ns": utc, "boottime_after_ns": after,
            "ntp_synchronized": synchronized}


def epoch_us(text):
    timestamp = datetime.fromisoformat(text)
    if timestamp.utcoffset() != timedelta(0):
        raise ValueError("Expected a UTC timestamp")
    return (timestamp - UNIX_EPOCH) // timedelta(microseconds=1)


def assess_clock(check, frames):
    """Report an offset change bound and whether saved frame times fit the bracket."""
    before, after = check["before"], check["after"]
    if before is None or after is None:
        return "missing_bracket"
    start_min = before["boottime_before_ns"]
    start_max = before["boottime_after_ns"]
    finish_min = after["boottime_before_ns"]
    finish_max = after["boottime_after_ns"]
    start, finish = before["realtime_ns"], after["realtime_ns"]
    if not 0 <= start_min <= start_max <= finish_min <= finish_max or not 0 < start <= finish:
        return "clock_order_invalid"
    change = finish - start
    minimum, maximum = change - (finish_max - start_min), change - (finish_min - start_max)
    check["offset_change_ns"] = {"minimum": minimum, "maximum": maximum}
    if before["ntp_synchronized"] is not True or after["ntp_synchronized"] is not True:
        return "sync_unverified"
    if max(abs(minimum), abs(maximum)) > check["max_shift_ns"]:
        return "offset_change_exceeds_bound"
    for frame in frames:
        try:
            opened, closed = (epoch_us(frame[key]) for key in ("started_at_utc", "completed_at_utc"))
        except (TypeError, ValueError):
            return "frame_times_unverified"
        if not start // 1_000 <= opened <= closed <= finish // 1_000:
            return "frame_times_unverified"
    return "verified" if frames else "frame_times_unverified"
