"""Shared validation for private OnStepX configuration and angle readbacks."""

from datetime import datetime, timedelta
from hashlib import sha256
import json

from dev_tools.probe_onstepx import FIRMWARE_REFERENCE, controller_settings
from mount.equatorial_bench import finite_number
from utils.observation import SHA256_HEX, manifest_bytes
from utils.observation_files import read_archive_file


MAX_EVIDENCE_BYTES = 256 * 1024


def numeric_axes(item, names, label):
    if not isinstance(item, dict) or set(item) != set(names) or not all(map(finite_number, item.values())):
        raise ValueError(f"Select two finite angles or bounds for {label}")
    return item


def instrument_angles(item):
    values = numeric_axes(item, ("axis1", "axis2"), "instrument axes")
    if any(abs(value) >= 10_000 for value in values.values()):
        raise ValueError("Instrument angles exceed the probe reply format")
    return values


def utc_time(value):
    recorded = datetime.fromisoformat(value)
    if recorded.utcoffset() != timedelta(0):
        raise ValueError("Use a UTC time for the bench evidence")
    return recorded


def pinned_file(root, path, digest, *, limit=MAX_EVIDENCE_BYTES):
    if not isinstance(path, str) or not path or not isinstance(digest, str) or not SHA256_HEX.fullmatch(digest):
        raise ValueError("Select a private evidence file and its exact SHA-256")
    raw = read_archive_file((root / path).resolve(strict=True), limit)
    if sha256(raw).hexdigest() != digest:
        raise ValueError("The private evidence file does not match its selected SHA-256")
    return raw


def readback(raw, expected_provenance):
    record = json.loads(raw)
    if (
        record["schema"] != "wanda.onstepx-readback/v1" or record["protocol_reference"] != FIRMWARE_REFERENCE
        or record["provenance"] != expected_provenance or record["mount"]["geometry"] != "gem"
        or record["instrument_axes"]["stationary_bracket"] is not True
    ):
        raise ValueError("Use the stationary GEM configuration probe with matching provenance")
    instrument_angles(record["instrument_axes"]["angles_deg"])
    firmware = record["firmware"]
    if firmware["product"] != "On-Step" or any(
        not isinstance(firmware[key], str) or not firmware[key].strip() for key in ("version", "pinmap")
    ):
        raise ValueError("The readback needs OnStepX firmware identity")
    moment = utc_time(record["read_at_utc"])
    settings = record["configuration"]
    if settings != controller_settings(settings["wire_readback"], record["mount"]["status_reply"]):
        raise ValueError("The configuration does not match its serialized replies")
    return moment, {"firmware": firmware, "settings": settings}


def readback_started(record, ended):
    if "read_started_at_utc" not in record:
        raise ValueError("Collect new controller readbacks with a recorded start and finish time")
    started = utc_time(record["read_started_at_utc"])
    if started > ended:
        raise ValueError("The controller readback start is after its completion")
    return started


def configuration_identity(configuration):
    return sha256(manifest_bytes(configuration)).hexdigest()
