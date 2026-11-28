"""Canonical JSON encoding for an observation manifest and its revision."""

import json


def manifest_bytes(data):
    return (json.dumps(data, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()
