"""Apply Home browser identity and explicit node grants to WANDA observations."""

import http.client
import json
import re
import time
from urllib.parse import urlsplit

from web.observation_access import ObservationAccess


COOKIE = "__Host-home"
SESSION_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
HUMAN_REF = re.compile(r"human:[A-Za-z0-9:._/-]{1,240}")
MAX_IDENTITY_BYTES = 8192


def lookup_identity(origin, token):
    target = urlsplit(origin)
    connection = http.client.HTTPSConnection(target.hostname, target.port, timeout=3)
    try:
        connection.request("GET", "/access/identity", headers={"Accept": "application/json", "Cookie": f"{COOKIE}={token}"})
        response = connection.getresponse()
        if response.status == 401:
            return None
        if response.status != 200:
            raise OSError("Home identity unavailable")
        raw = response.read(MAX_IDENTITY_BYTES + 1)
        if len(raw) > MAX_IDENTITY_BYTES:
            raise OSError("Home identity response too large")
        return json.loads(raw)
    finally:
        connection.close()


def create_home_authorizer(origin, *, node_id, readers, capturers, motion_operators=None):
    if not isinstance(origin, str):
        raise ValueError("Select the exact registered HTTPS Home origin")
    target = urlsplit(origin)
    if (
        target.scheme != "https" or not target.hostname or target.username is not None or target.password is not None
        or target.port == 0
        or origin != f"https://{target.netloc}" or any(ord(char) < 33 or ord(char) > 126 for char in origin)
    ):
        raise ValueError("Select the exact registered HTTPS Home origin")
    grants = {"read": readers, "capture": capturers, "motion": [] if motion_operators is None else motion_operators}
    for operation, actors in grants.items():
        if not isinstance(actors, list) or not all(isinstance(actor, str) and HUMAN_REF.fullmatch(actor) for actor in actors):
            raise ValueError(f"Select exact Home human references for the {operation} grant")
    if not readers:
        raise ValueError("The archive needs an explicit reader grant")
    grants = {operation: frozenset(actors) for operation, actors in grants.items()}

    def authorize(request, selected_node, operation):
        values = request.cookies.getlist(COOKIE)
        if len(values) != 1 or not SESSION_TOKEN.fullmatch(values[0]):
            return ObservationAccess(None)
        identity = lookup_identity(origin, values[0])
        if identity is None:
            return ObservationAccess(None)
        if (
            not isinstance(identity, dict) or identity.get("contract") != "dm.home-session/v1"
            or identity.get("origin") != origin or type(identity.get("expires")) is not int
            or not isinstance(identity.get("actor"), dict)
        ):
            raise OSError("Home identity response does not match the selected origin or contract")
        if identity["expires"] <= time.time():
            return ObservationAccess(None)
        actor = identity["actor"]
        reference = actor.get("ref")
        if not isinstance(reference, str) or not reference:
            raise OSError("Home identity response is missing its actor reference")
        allowed = actor.get("kind") == "human" and selected_node == node_id and reference in grants.get(operation, ())
        if request.method == "POST":
            site = request.headers.get("Sec-Fetch-Site")
            allowed = allowed and request.headers.get("Origin") == origin and site != "cross-site"
            if operation == "motion":
                allowed = allowed and site in (None, "same-origin")
        return ObservationAccess(reference, allowed)

    return authorize
