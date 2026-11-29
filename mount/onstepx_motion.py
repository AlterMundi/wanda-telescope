"""OnStepX wire exchanges for an already owned mount-controller transport."""

from contextlib import contextmanager
from dataclasses import dataclass
import re
from threading import Lock

from dev_tools.probe_onstepx import (
    FIRMWARE_REFERENCE, FIRMWARE_VERSION, ProbeError, STATUS, _query, checked_coordinates, decode_mount_status,
    stationary_gem_status,
)
from mount.equatorial_bench import finite_number


TARGET_RA = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]\.[0-9]{4}")
TARGET_DEC = re.compile(r"[+-][0-9]{2}\*[0-5][0-9]:[0-5][0-9]\.[0-9]{3}")
TRACKING_OFFSET = re.compile(r"[+-]?[0-9]{1,3}\.[0-9]{8}")
DESTINATION = {"0": "east", "1": "west", "2": None}


class ControllerRefused(ValueError):
    """An explicit refusal before a movement command was submitted."""


class ControllerUncertain(RuntimeError):
    """A wire failure or unexpected movement outcome requires local observation."""


@dataclass(frozen=True)
class GoToTarget:
    """The exact native coordinates selected by the owning planner."""

    ra: str
    dec: str
    pier_side: str

    def __post_init__(self):
        if not isinstance(self.ra, str) or not TARGET_RA.fullmatch(self.ra):
            raise ValueError("Select exact native target RA as HH:MM:SS.SSSS")
        if not isinstance(self.dec, str) or not TARGET_DEC.fullmatch(self.dec):
            raise ValueError("Select exact signed native target DEC as sDD*MM:SS.SSS")
        checked_coordinates(self.ra, self.dec)
        if self.pier_side not in ("east", "west"):
            raise ValueError("Select the approved arrival pier side")


class OnStepXMotion:
    """Serialize fixed commands on one owned port and fence uncertain writes."""

    def __init__(self, port, firmware, *, timeout):
        if (
            not finite_number(timeout) or timeout <= 0 or not isinstance(firmware, dict)
            or set(firmware) != {"product", "version", "pinmap"} or firmware["product"] != "On-Step"
            or any(not isinstance(firmware[key], str) or not firmware[key].strip() for key in ("version", "pinmap"))
            or not FIRMWARE_VERSION.fullmatch(firmware["version"])
        ):
            raise ValueError("Select the exact verified OnStepX product, version, pinmap and a bounded timeout")
        self._port = port
        self._timeout = timeout
        self._lock = Lock()
        self._fenced = False
        with self._exchange():
            self._firmware = {}
            for key, query in (("product", b":GVP#"), ("version", b":GVN#"), ("pinmap", b":GVH#")):
                self._firmware[key] = self._text(query)
                if self._firmware[key] != firmware[key]:
                    raise ControllerRefused("The serial controller does not match the selected firmware identity")
            if self._status()["geometry"] != "gem":
                raise ControllerRefused("The selected controller must report GEM geometry")

    @contextmanager
    def _exchange(self):
        with self._lock:
            if self._fenced:
                raise ControllerUncertain("The controller exchange is fenced pending local observation")
            try:
                yield
            except (OSError, ProbeError) as error:
                self._fenced = True
                raise ControllerUncertain("The controller exchange did not produce a verified reply") from error
            except ControllerUncertain:
                self._fenced = True
                raise

    def _empty_input(self):
        if self._port.in_waiting:
            raise ProbeError("Unexpected input on the selected serial channel")

    def _text(self, command):
        self._empty_input()
        reply = _query(self._port, command, self._timeout)
        self._empty_input()
        return reply

    def _write(self, command):
        self._empty_input()
        if self._port.write(command) != len(command):
            raise ProbeError("The serial command did not finish writing")

    def _digit(self, command, allowed):
        self._write(command)
        self._port.timeout = self._timeout
        reply = self._port.read(1)
        if len(reply) != 1 or reply not in allowed:
            raise ProbeError("The controller did not return the expected single-byte reply")
        self._empty_input()
        return reply.decode("ascii")

    def _status(self):
        return decode_mount_status(self._text(b":GU#"))

    def status(self):
        with self._exchange():
            return self._status()

    def _ready(self):
        mount = self._status()
        status = mount["status_reply"]
        if (
            not stationary_gem_status(status) or mount["park"] != "unparked" or mount["pier_side"] is None
            or any(flag in STATUS.fullmatch(status).group(1) for flag in "arst(Oke")
        ):
            raise ControllerRefused("Select a stationary, unparked GEM with a known pier side and simple sidereal settings")
        return mount

    def _check_tracking_offsets(self):
        for command in (b":GXTR#", b":GXTD#"):
            offset = self._text(command)
            if not TRACKING_OFFSET.fullmatch(offset):
                raise ProbeError("The OnStepX tracking offset used an unexpected format")
            if float(offset) != 0:
                raise ControllerRefused("The selected motion requires zero custom tracking offsets")

    def goto(self, target, *, permits, final_permit=None):
        """Submit one ready, owner-approved path and retain the wire acknowledgement."""
        if (not isinstance(target, GoToTarget) or not callable(permits)
                or (final_permit is not None and not callable(final_permit))):
            raise ValueError("Supply an exact target and an operation-specific local permit")
        with self._exchange():
            before = self._ready()
            if self._digit(f":Sr{target.ra}#".encode(), b"01") != "1":
                raise ControllerRefused("The controller refused the target RA")
            if self._digit(f":Sd{target.dec}#".encode(), b"01") != "1":
                raise ControllerRefused("The controller refused the target DEC")
            ra, dec = self._text(b":GrH#"), self._text(b":GdH#")
            if (ra, dec) != (target.ra, target.dec):
                raise ControllerRefused("The stored target differs from the selected coordinates")
            arrival = DESTINATION[self._digit(b":MD#", b"012")]
            if arrival != target.pier_side or permits(target, before["pier_side"]) is not True:
                raise ControllerRefused("The destination and path require the selected local permit")
            if self._ready() != before:
                raise ControllerRefused("The controller state changed while selecting the path")
            self._check_tracking_offsets()
            if final_permit is not None and final_permit(target, before["pier_side"]) is not True:
                raise ControllerRefused("The GoTo path exceeded the current independent motion window")
            code = self._digit(b":MS#", b"0123456789")
            if code != "0":
                raise ControllerUncertain(f"GoTo returned code {code}; verify the hardware state locally")
            return {**self._acknowledgement("slew", code), "start_pier_side": before["pier_side"],
                    "target": {"ra": ra, "dec": dec, "pier_side": arrival}}

    def start_sidereal(self, *, permits, final_permit=None):
        """Ask a ready controller for sidereal tracking after a local permit."""
        if not callable(permits) or (final_permit is not None and not callable(final_permit)):
            raise ValueError("Supply an operation-specific local permit")
        with self._exchange():
            before = self._ready()
            if permits(before["pier_side"]) is not True or self._ready() != before:
                raise ControllerRefused("The tracking path requires the current local permit and state")
            self._check_tracking_offsets()
            if final_permit is not None and final_permit(before["pier_side"]) is not True:
                raise ControllerRefused("The tracking path exceeded the current independent motion window")
            self._write(b":TQ#")
            code = self._digit(b":Te#", b"01")
            if code != "1":
                raise ControllerUncertain("Tracking was not confirmed after setting the rate")
            receipt = self._acknowledgement("track", code)
            mount = receipt["controller_status"]
            flags = STATUS.fullmatch(mount["status_reply"]).group(1)
            if not mount["tracking"] or mount["goto_active"] or any(flag in flags for flag in "(Ok"):
                raise ControllerUncertain("The controller did not report the selected tracking state")
            return receipt

    def stop(self):
        """Request a controller halt and disable tracking on the owned port."""
        with self._exchange():
            self._write(b":Q#")
            code = self._digit(b":Td#", b"01")
            if code != "1":
                raise ControllerUncertain("The controller did not acknowledge disabling tracking")
            receipt = self._acknowledgement("stop", code)
            receipt["controller_idle_reported"] = stationary_gem_status(receipt["controller_status"]["status_reply"])
            return receipt

    def _acknowledgement(self, operation, code):
        status = self._status()
        if status["geometry"] != "gem":
            raise ControllerUncertain("The controller returned an unexpected mount geometry after the command")
        if operation != "stop" and (status["error_code"] != 0 or status["park"] != "unparked"):
            raise ControllerUncertain("The movement was acknowledged but the controller reported a fault or park state")
        return {
            "schema": "wanda.onstepx-motion-ack/v1", "protocol_reference": FIRMWARE_REFERENCE,
            "operation": operation, "reply": code, "firmware": dict(self._firmware),
            "controller_status": status,
        }
