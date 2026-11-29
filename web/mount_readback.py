"""Serve recent, locally collected OnStepX status through the WANDA node grant."""

from datetime import datetime, timezone
from hashlib import sha256
import math
from pathlib import Path

from dev_tools.export_pi_observation import load_object
from dev_tools.probe_onstepx import (
    FIRMWARE_REFERENCE, FIRMWARE_VERSION, checked_coordinates, decode_mount_status, private_snapshot_path,
)
from mount.onstepx_evidence import utc_time
from utils.observation import OBSERVATION_ID, OBSERVATORY_PREFIX, manifest_bytes
from utils.observation_files import MAX_MANIFEST_BYTES, read_archive_file
from web.api_responses import error_response, success_response


MOUNT_READBACK_PATH = OBSERVATORY_PREFIX + "/mount/readback"


def register_mount_readback(app, node_id, settings):
    if not isinstance(settings, dict) or set(settings) != {
        "assembly_id", "snapshot", "provenance", "firmware", "max_age_seconds",
    }:
        raise ValueError("Select the mount assembly, local snapshot, provenance, firmware and maximum age")
    path = private_snapshot_path(Path(settings["snapshot"]))
    assembly, kind, firmware, max_age = (settings[key] for key in (
        "assembly_id", "provenance", "firmware", "max_age_seconds",
    ))
    if not isinstance(assembly, str) or not OBSERVATION_ID.fullmatch(assembly):
        raise ValueError("Select the exact mount assembly ID")
    if kind not in ("simulated", "controller-reported"):
        raise ValueError("Select simulated or controller-reported mount provenance")
    if (
        not isinstance(firmware, dict) or set(firmware) != {"product", "version", "pinmap"}
        or firmware["product"] != "On-Step"
        or not isinstance(firmware["version"], str) or not FIRMWARE_VERSION.fullmatch(firmware["version"])
        or not isinstance(firmware["pinmap"], str) or not firmware["pinmap"].strip()
    ):
        raise ValueError("Select the product, version and pinmap from the controller identification")
    if type(max_age) not in (int, float) or not math.isfinite(max_age) or max_age <= 0:
        raise ValueError("Select a positive maximum snapshot age in seconds")

    @app.get(MOUNT_READBACK_PATH)
    def mount_readback():
        try:
            raw = read_archive_file(path, MAX_MANIFEST_BYTES)
            snapshot = load_object(raw, "OnStepX snapshot")
            if (
                snapshot["schema"] != "wanda.onstepx-readback/v1" or snapshot["provenance"] != kind
                or snapshot["protocol_reference"] != FIRMWARE_REFERENCE
                or snapshot["firmware"] != firmware or snapshot["status_bracket"] is not True
            ):
                raise ValueError("The snapshot must match the selected controller and status bracket")
            started = utc_time(snapshot["read_started_at_utc"])
            finished = utc_time(snapshot["read_at_utc"])
            now = datetime.now(timezone.utc)
            valid_for = max_age - (now - started).total_seconds()
            if not started <= finished <= now or valid_for <= 0:
                raise ValueError("The snapshot is outside the selected age bound")
            mount = decode_mount_status(snapshot["mount"]["status_reply"])
            if mount["geometry"] != "gem" or manifest_bytes(mount) != manifest_bytes(snapshot["mount"]):
                raise ValueError("The snapshot does not match the reported GEM state")
            coordinates = snapshot["reported_coordinates"]
            reported = checked_coordinates(coordinates["ra"], coordinates["declination"])
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            return error_response(
                code="MOUNT_READBACK_UNAVAILABLE", message="A current mount readback is unavailable", http_status=503,
            )
        return success_response({
            "schema": "wanda.mount-readback-status/v1", "node_id": node_id,
            "assembly_id": assembly, "provenance": kind, "command_enabled": False,
            "readback_sha256": sha256(raw).hexdigest(), "read_started_at_utc": snapshot["read_started_at_utc"],
            "read_at_utc": snapshot["read_at_utc"], "firmware": firmware,
            "valid_for_seconds": valid_for,
            "mount": mount, "reported_coordinates": reported,
        })
