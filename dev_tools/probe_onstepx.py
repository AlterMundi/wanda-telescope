"""Read identity, mount state and reported coordinates from a selected OnStepX port."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import stat
from time import monotonic


MAX_REPLY_BYTES = 80
FIRMWARE_REFERENCE = "dcf7e002a80c9b0fd522f506281e45f0152369b5"
STATUS = re.compile(r"([nNpIPFeHhBSGgrst(OkwuvzaR/,~;^]*)([EKAL])([oTW])([0-9]{2})([0-~])")
RA = re.compile(r"([01][0-9]|2[0-4]):([0-5][0-9])(?:\.([0-9])|:([0-5][0-9])(?:\.([0-9]{4}))?)")
DEC = re.compile(r"[+-]([0-9]{2})\*([0-5][0-9])(?::([0-5][0-9])(?:\.([0-9]{3}))?)?")
INSTRUMENT_ANGLE = re.compile(r"[+-]?[0-9]{1,4}\.[0-9]{6}")
PIER_SIDES = {"o": None, "T": "east", "W": "west"}
SIGNED_INT = r"[+-]?[0-9]{1,7}"
PERIOD = r"[0-9]{1,8}\.[0-9]{3}"
CONFIG_QUERIES = (
    ("axis1_min_deg", b":GXEe#", SIGNED_INT),
    ("axis1_max_deg", b":GXEw#", SIGNED_INT),
    ("axis2_min_deg", b":GXEC#", SIGNED_INT),
    ("axis2_max_deg", b":GXED#", SIGNED_INT),
    ("axis1_steps_per_deg", b":GXE4#", r"[1-9][0-9]{0,9}"),
    ("axis2_steps_per_deg", b":GXE5#", r"[1-9][0-9]{0,9}"),
    ("east_meridian_minutes", b":GXE9#", SIGNED_INT),
    ("west_meridian_minutes", b":GXEA#", SIGNED_INT),
    ("horizon_deg", b":Gh#", r"[+-][0-9]{1,2}\*"),
    ("overhead_deg", b":Go#", r"[0-9]{2}\*"),
    ("saved_mount_type", b":GXEM#", r"[0-9]"),
    ("slew_current_us_per_step", b":GX92#", PERIOD),
    ("slew_base_us_per_step", b":GX93#", PERIOD),
    ("slew_fastest_us_per_step", b":GX99#", PERIOD),
    ("automatic_flip", b":GX95#", r"[01]"),
    ("preferred_pier_side", b":GX96#", r"[EWBA]"),
    ("home_sense_and_offsets_arcsec", b":h?#", rf"[01],{SIGNED_INT},{SIGNED_INT}"),
)


class ProbeError(ValueError):
    pass


def _query(port, command, timeout):
    if port.write(command) != len(command):
        raise ProbeError(f"Short write for {command.decode()}")
    deadline = monotonic() + timeout
    reply = bytearray()
    while len(reply) <= MAX_REPLY_BYTES:
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        port.timeout = remaining
        char = port.read(1)
        if not char:
            break
        if char == b"#" and reply:
            return reply.decode("ascii")
        if len(char) != 1 or not 32 <= char[0] <= 126 or char == b"#":
            raise ProbeError(f"Invalid reply framing for {command.decode()}")
        reply.extend(char)
    raise ProbeError(f"Incomplete or oversized reply for {command.decode()}")


def _instrument_axes(port, timeout):
    replies = [_query(port, command, timeout) for command in (b":GX42#", b":GX43#")]
    if not all(INSTRUMENT_ANGLE.fullmatch(reply) for reply in replies):
        raise ProbeError("Unrecognized decimal instrument-axis reply")
    return dict(zip(("axis1", "axis2"), map(float, replies)))


def stationary_gem_status(reply, *, pier_side=None):
    parsed = STATUS.fullmatch(reply)
    if not parsed:
        return False
    flags, geometry, side, _, error = parsed.groups()
    return (
        geometry == "E" and error == "0" and "n" in flags and "N" in flags
        and (("p" in flags) != ("P" in flags)) and not any(flag in flags for flag in "hIGgFw")
        and (pier_side is None or PIER_SIDES[side] == pier_side)
    )


def controller_settings(wire, status):
    """Keep the firmware's rounded configuration separate from axis measurements."""
    if not isinstance(wire, dict) or set(wire) != {key for key, _, _ in CONFIG_QUERIES}:
        raise ProbeError("Incomplete OnStepX configuration replies")
    for key, command, pattern in CONFIG_QUERIES:
        if not isinstance(wire[key], str) or not re.fullmatch(pattern, wire[key]):
            raise ProbeError(f"Unrecognized configuration reply for {command.decode()}")
    if (
        any(not -360 <= int(wire[f"axis{axis}_min_deg"]) < int(wire[f"axis{axis}_max_deg"]) <= 360 for axis in (1, 2))
        or not -90 <= int(wire["horizon_deg"][:-1]) < int(wire["overhead_deg"][:-1]) <= 90
        or any(float(wire[f"slew_{period}_us_per_step"]) <= 0 for period in ("current", "base", "fastest"))
    ):
        raise ProbeError("Configuration reply bounds are inconsistent")
    if not isinstance(status, str) or not stationary_gem_status(status):
        raise ProbeError("Configuration readback requires idle GEM status")
    flags = STATUS.fullmatch(status).group(1)
    if ("u" in flags and "v" in flags) or ("a" in flags) != (wire["automatic_flip"] == "1"):
        raise ProbeError("Configuration disagrees with the controller's flip status")
    return {
        "wire_readback": wire,
        "auto_home_at_boot": "B" in flags,
        "flip_home_mode": "pause" if "u" in flags else "visit" if "v" in flags else "direct",
    }


def _read_settings(port, timeout, status):
    wire = {key: _query(port, command, timeout) for key, command, _ in CONFIG_QUERIES}
    return controller_settings(wire, status)


def read_controller(port, *, timeout, simulated=False, stationary_axes=False, configuration=False):
    """Issue only the fixed inspection queries against the pinned firmware contract."""
    read_started = datetime.now(timezone.utc) if configuration else None
    product = _query(port, b":GVP#", timeout)
    if product != "On-Step":
        raise ProbeError("Product reply does not match the selected OnStepX firmware")
    firmware = _query(port, b":GVN#", timeout)
    if not re.fullmatch(r"[0-9]+\.[0-9]{2}[A-Za-z0-9.-]*", firmware):
        raise ProbeError("Invalid firmware version reply")
    pinmap = _query(port, b":GVH#", timeout)
    raw_status = _query(port, b":GU#", timeout)
    parsed = STATUS.fullmatch(raw_status)
    if not parsed:
        raise ProbeError("Unrecognized packed mount status")
    flags, geometry, side, rates, error = parsed.groups()
    park_states = {"p": "unparked", "I": "parking", "P": "parked", "F": "failed"}
    park = [value for marker, value in park_states.items() if marker in flags]
    if len(park) != 1:
        raise ProbeError("Packed mount status did not identify one park state")
    stationary = stationary_axes or configuration
    if stationary and not stationary_gem_status(raw_status):
        raise ProbeError("Stationary axes require an idle GEM with tracking off and no reported fault")
    before = _instrument_axes(port, timeout) if stationary else None
    settings = _read_settings(port, timeout, raw_status) if configuration else None

    right_ascension = _query(port, b":GR#", timeout)
    declination = _query(port, b":GD#", timeout)
    ascension_fields = RA.fullmatch(right_ascension)
    declination_fields = DEC.fullmatch(declination)
    if not ascension_fields or not declination_fields:
        raise ProbeError("Unrecognized reported RA or declination format")
    hours, *fractions = ascension_fields.groups()
    degrees, *subdegrees = declination_fields.groups()
    if (hours == "24" and any(int(field or 0) for field in fractions)) or int(degrees) > 90 or (
        degrees == "90" and any(int(field or 0) for field in subdegrees)
    ):
        raise ProbeError("Reported RA or declination is outside its coordinate range")

    if configuration and settings != _read_settings(port, timeout, raw_status):
        raise ProbeError("Controller configuration changed during readback")
    if stationary:
        after = _instrument_axes(port, timeout)
        closing_status = _query(port, b":GU#", timeout)
        if before != after or closing_status != raw_status:
            raise ProbeError("Controller axes or state changed during the stationary sample")

    result = {
        "schema": "wanda.onstepx-readback/v1",
        "provenance": "simulated" if simulated else "controller-reported",
        "protocol_reference": FIRMWARE_REFERENCE,
        "read_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "firmware": {"product": product, "version": firmware, "pinmap": pinmap},
        "mount": {
            "geometry": {"E": "gem", "K": "fork", "A": "altazimuth", "L": "altalt"}[geometry],
            "pier_side": PIER_SIDES[side],
            "tracking": "n" not in flags,
            "goto_active": "N" not in flags,
            "at_home": "H" in flags,
            "homing": "h" in flags,
            "auto_home_at_boot": "B" in flags,
            "park": park[0],
            "pulse_guide_rate_code": int(rates[0]),
            "guide_rate_code": int(rates[1]),
            "error_code": ord(error) - ord("0"),
            "status_reply": raw_status,
        },
        "reported_coordinates": {"ra": right_ascension, "declination": declination},
    }
    if stationary:
        result["instrument_axes"] = {"angles_deg": before, "stationary_bracket": True}
    if configuration:
        result["configuration"] = settings
        result["read_started_at_utc"] = read_started.isoformat().replace("+00:00", "Z")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("device", type=Path, help="Explicit serial character device path")
    parser.add_argument("--baud", type=int, required=True, help="Baud rate configured by the controller owner")
    parser.add_argument("--simulated", action="store_true", help="Label an emulator or test-port readback")
    parser.add_argument("--stationary-axes", action="store_true", help="Read decimal axis angles and verify stationary readback")
    parser.add_argument("--configuration", action="store_true", help="Read the idle GEM's limits, slew, pier-side and home settings twice")
    args = parser.parse_args()
    try:
        import serial
    except ImportError:
        parser.exit(1, "Install pySerial in the selected bench environment.\n")

    try:
        if args.baud <= 0 or not args.device.is_absolute() or not stat.S_ISCHR(args.device.stat().st_mode):
            raise ProbeError("Select an absolute character device and a positive baud rate")
        with serial.Serial(
            port=None, baudrate=args.baud, timeout=2, write_timeout=2, exclusive=True,
        ) as port:
            port.port = str(args.device)
            port.dtr = False
            port.rts = False
            port.open()
            port.reset_input_buffer()
            result = read_controller(port, timeout=2, simulated=args.simulated, stationary_axes=args.stationary_axes,
                                     configuration=args.configuration)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
