"""Shared identifiers and canonical JSON for WANDA observations."""

import json
import re


OBSERVATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
CAPTURE_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
SHA256_HEX = re.compile(r"[a-f0-9]{64}")
OBSERVATORY_PREFIX = "/api/observatory/v1"


def manifest_bytes(data):
    return (json.dumps(data, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()
