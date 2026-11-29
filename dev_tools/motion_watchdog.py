"""Rehearse a separate drive inhibit on a private inherited socket pair."""

import socket
from time import monotonic

from mount.equatorial_bench import finite_number


ARM, KEEP, IDLE, TRIP = b"A", b"K", b"I", b"T"
ACK = b"1"


def run_watchdog(channel, inhibit, *, keepalive_timeout_s, run_limit_s):
    """Own one simulated inhibit independently from the WANDA process."""
    if not callable(inhibit) or any(
        not finite_number(value) or value <= 0 for value in (keepalive_timeout_s, run_limit_s)
    ):
        raise ValueError("Select finite positive watchdog limits and a simulated inhibit")

    heartbeat_deadline = run_deadline = None
    while True:
        now = monotonic()
        if run_deadline is not None:
            remaining = min(heartbeat_deadline, run_deadline) - now
            if remaining <= 0:
                return inhibit("run_limit" if now >= run_deadline else "keepalive_timeout")
        else:
            remaining = None
        channel.settimeout(remaining)
        try:
            command = channel.recv(1)
        except TimeoutError:
            continue
        except OSError:
            command = b""
        now = monotonic()
        if run_deadline is not None and now >= min(heartbeat_deadline, run_deadline):
            return inhibit("run_limit" if now >= run_deadline else "keepalive_timeout")
        if not command:
            return inhibit("owner_disconnected") if run_deadline is not None else None
        if command == ARM and run_deadline is None:
            run_deadline = now + run_limit_s
            heartbeat_deadline = now + keepalive_timeout_s
        elif command == KEEP and run_deadline is not None:
            heartbeat_deadline = now + keepalive_timeout_s
        elif command == IDLE and run_deadline is not None:
            heartbeat_deadline = run_deadline = None
        elif command == TRIP and run_deadline is not None:
            return inhibit("owner_stop_unverified")
        else:
            return inhibit("invalid_watchdog_transition") if run_deadline is not None else None
        try:
            # A stalled WANDA reader must not hold the independent cut open.
            channel.setblocking(False)
            if channel.send(ACK) != len(ACK):
                raise OSError("Incomplete watchdog acknowledgement")
        except OSError:
            return inhibit("owner_disconnected") if run_deadline is not None else None


class WatchdogLink:
    """Send lease events over an explicitly owned local stream socket."""

    def __init__(self, channel, *, timeout_s):
        if (not isinstance(channel, socket.socket) or channel.family != socket.AF_UNIX
                or not finite_number(timeout_s) or timeout_s <= 0):
            raise ValueError("Select the private local watchdog socket and its response deadline")
        self._channel = channel
        self._channel.settimeout(timeout_s)

    def _exchange(self, command):
        try:
            self._channel.sendall(command)
            if self._channel.recv(1) == ACK:
                return True
        except OSError:
            pass
        self._channel.close()
        return False

    def arm(self):
        return self._exchange(ARM)

    def keepalive(self):
        return self._exchange(KEEP)

    def confirm_idle(self):
        return self._exchange(IDLE)

    def trip(self):
        """Request inhibit, with its observation retained by the watchdog owner."""
        try:
            self._channel.sendall(TRIP)
        except OSError:
            pass
        self._channel.close()
