"""Verify one pinned observation as delivered to WANDA and Holodeck readers."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta
from getpass import GetPassWarning, getpass
from hashlib import sha256
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
import re
from urllib.parse import urlsplit
from warnings import catch_warnings, simplefilter

from PIL import Image

from dev_tools.export_pi_observation import load_object, measured_field_of_view
from utils.observation import OBSERVATION_ID, OBSERVATION_REVISION_HEADER, SHA256_HEX, manifest_bytes
from utils.observation_files import (
    MAX_MANIFEST_BYTES, read_archive_file, validate_archive_jpeg, validate_archive_manifest,
)
from web.observation_home import COOKIE, SESSION_TOKEN


ARCHIVE_PATH = re.compile(r"(?:/[A-Za-z0-9_-][A-Za-z0-9._~-]*)+/?")
DEFAULT_IMAGE_LIMIT = 32 * 1024 * 1024
MAX_ROOM_BYTES = 256 * 1024
HOLODECK_SESSION = re.compile(r"[a-f0-9]{40}")


def receiving_base(url, *, allow_root=False):
    target = urlsplit(url)
    path_ok = ARCHIVE_PATH.fullmatch(target.path) or (allow_root and target.path in ("", "/"))
    if (
        target.scheme != "https" or not target.hostname or target.port == 0 or target.username is not None
        or target.password is not None or not path_ok
        or any(not 33 <= ord(char) <= 126 or char in "\\?#" for char in url)
    ):
        raise ValueError("Select an exact HTTPS archive or room base path without credentials")
    return target


@contextmanager
def get_response(target, path, headers):
    connection = HTTPSConnection(target.hostname, target.port, timeout=10)
    try:
        connection.request("GET", path, headers=headers)
        yield connection.getresponse()
    finally:
        connection.close()


def read_body(reply, limit, content_type, *, private):
    if private:
        cache = {item.strip().lower() for item in reply.getheader("Cache-Control", "").split(",")}
        if not {"private", "no-store"} <= cache:
            raise ValueError("The authorized response is missing private, no-store caching")
    if reply.getheader("Content-Type", "").split(";")[0].strip().lower() != content_type:
        raise ValueError("The authorized response has an unexpected media type")
    body = reply.read(limit + 1)
    if len(body) > limit:
        raise ValueError("The authorized response exceeds its selected bound")
    return body


class ArchiveReader:
    def __init__(self, url, session):
        self.target = receiving_base(url)
        if not isinstance(session, str) or not SESSION_TOKEN.fullmatch(session):
            raise ValueError("Use one valid Home session")
        self.session = session

    def read(self, resource, *, revision, limit, content_type):
        path = self.target.path.rstrip("/") + "/" + resource
        for auth in (False, True):
            headers = {"Accept": content_type}
            if auth:
                headers["Cookie"] = f"{COOKIE}={self.session}"
            if revision:
                headers[OBSERVATION_REVISION_HEADER] = revision
            with get_response(self.target, path, headers) as reply:
                served_revision = reply.getheader(OBSERVATION_REVISION_HEADER)
                if not auth:
                    if reply.status not in (401, 403) or served_revision is not None:
                        raise ValueError(f"The anonymous {resource} request did not receive a private denial")
                    continue
                if reply.status != 200:
                    raise ValueError(f"The authorized {resource} request returned HTTP {reply.status}")
                return served_revision, read_body(reply, limit, content_type, private=True)


class HolodeckReader:
    def __init__(self, url, sessions):
        self.target = receiving_base(url, allow_root=True)
        self.space_path = self.target.path.rstrip("/") + "/api/space"
        if not isinstance(sessions, dict) or set(sessions) != {"home_session", "holodeck_session"}:
            raise ValueError("Select the two current session values for the Holodeck origin")
        home, room = sessions["home_session"], sessions["holodeck_session"]
        if (
            not isinstance(home, str) or not SESSION_TOKEN.fullmatch(home)
            or not isinstance(room, str) or not HOLODECK_SESSION.fullmatch(room)
        ):
            raise ValueError("Invalid session values for the selected Holodeck origin")
        self.cookie = f"{COOKIE}={home}; holodeck_session={room}"

    def read(self, path, *, limit, content_type, private=False):
        headers = {"Accept": content_type}
        with get_response(self.target, path, headers) as reply:
            if reply.status not in (401, 403, 404):
                raise ValueError("The anonymous Holodeck request did not receive a private denial")
        with get_response(self.target, path, {**headers, "Cookie": self.cookie}) as reply:
            if reply.status != 200:
                raise ValueError(f"The authorized Holodeck request returned HTTP {reply.status}")
            return read_body(reply, limit, content_type, private=private)

    def verify(self, observation, revision, room):
        if not isinstance(room, str) or not OBSERVATION_ID.fullmatch(room):
            raise ValueError("Select the exact existing Holodeck room ID")
        raw = self.read(self.space_path, limit=MAX_ROOM_BYTES, content_type="application/json")
        space = load_object(raw, "Authorized Holodeck space")
        projection = space.get("wandaObservatory")
        if space.get("id") != room or not isinstance(projection, dict):
            raise ValueError("The authorized session must already be in the selected Holodeck room with a WANDA observation")

        image = observation["image"]
        media_path = (
            f"{self.space_path}/wanda/media/{observation['node_id']}/{observation['capture_id']}/{image['sha256']}/full.jpg"
        )
        if projection.get("eyepiece") != media_path:
            raise ValueError("The Holodeck eyepiece must refer to the exact observation on the selected origin")
        original = self.read(media_path, limit=image["byte_count"], content_type="image/jpeg", private=True)
        report = verify_holodeck_projection(observation, revision, projection, original)
        return {
            **report, "room_id": room, "projection_sha256": sha256(manifest_bytes(projection)).hexdigest(),
            "authorized_room_read_verified": True, "anonymous_room_and_media_denied": True,
        }


def utc(value):
    timestamp = datetime.fromisoformat(value)
    if timestamp.utcoffset() != timedelta(0):
        raise ValueError("A completed observation must retain its UTC time")
    return timestamp


def verify_archive_delivery(reader, *, node, revision, provenance, image_limit=DEFAULT_IMAGE_LIMIT):
    if not OBSERVATION_ID.fullmatch(node) or not SHA256_HEX.fullmatch(revision):
        raise ValueError("Select an exact node ID and observation revision")
    mode = {"physical": "recorded", "simulated": "fixture"}[provenance]
    header, raw = reader.read("status", revision=None, limit=MAX_MANIFEST_BYTES, content_type="application/json")
    response = load_object(raw, "Archive status response")
    status = response.get("data")
    if (
        response.get("success") is not True or not isinstance(status, dict) or status["schema"] != "wanda.node-status/v1"
        or status["node_id"] != node or status["observation_revision"] != revision or header != revision
        or status["availability"] != "archived" or status["camera_ready"] is not False or status["mode"] != mode
    ):
        raise ValueError("The authorized status does not match the selected archived observation")

    header, manifest = reader.read("latest.json", revision=revision, limit=MAX_MANIFEST_BYTES,
                                   content_type="application/json")
    if header != revision:
        raise ValueError("The archive manifest response changed revision")
    observation = validate_archive_manifest(manifest, node, revision)
    if observation["capture_id"] != status["latest_capture_id"] or observation["provenance"]["kind"] != provenance:
        raise ValueError("The observation capture or provenance differs from the selected status")
    completed = utc(observation["completed_at_utc"])
    started = observation.get("started_at_utc")
    if started is not None and utc(started) > completed:
        raise ValueError("The observation start is after completion")
    orientation = observation["orientation"]
    if (
        orientation["pixel_origin"] != "top-left" or orientation["pixel_x"] != "right"
        or orientation["pixel_y"] != "down" or type(orientation["mirrored"]) is not bool
    ):
        raise ValueError("The observation does not preserve WANDA image coordinates")
    source = observation["provenance"]
    if provenance == "physical" and (
        any(not isinstance(source.get(key), str) or not source[key].strip() for key in ("sensor", "lens", "clock_source"))
        or source.get("controls") != "same-frame-libcamera"
        or type(observation["exposure_us"]) is not int or observation["exposure_us"] <= 0
        or type(observation["analogue_gain"]) not in (float, int) or not 0 < observation["analogue_gain"] < float("inf")
        or measured_field_of_view(observation) is None
    ):
        raise ValueError("Physical first light requires sensor, lens, clock, measured exposure and gain, and field of view")

    image = observation["image"]
    if image["byte_count"] > image_limit:
        raise ValueError("The observation image exceeds the selected delivery bound")
    header, jpeg = reader.read(image["path"], revision=revision, limit=image["byte_count"], content_type="image/jpeg")
    if header != revision:
        raise ValueError("The archive media response changed revision")
    validate_archive_jpeg(jpeg, image)
    return observation


def same_json_value(first, second):
    if isinstance(first, dict) and isinstance(second, dict):
        return first.keys() == second.keys() and all(same_json_value(first[key], second[key]) for key in first)
    if isinstance(first, list) and isinstance(second, list):
        return len(first) == len(second) and all(same_json_value(left, right) for left, right in zip(first, second))
    if type(first) in (int, float) and type(second) in (int, float):
        return first == second
    return type(first) is type(second) and first == second


def verify_holodeck_projection(observation, revision, projection, original):
    image = observation["image"]
    expected = {
        "nodeId": observation["node_id"], "captureId": observation["capture_id"], "revision": revision,
        "simulated": observation["provenance"]["kind"] == "simulated", "clock": observation["provenance"]["clock"],
        "exposureUs": observation["exposure_us"], "analogueGain": observation["analogue_gain"],
        "width": image["width_px"], "height": image["height_px"], "sha256": image["sha256"],
    }
    if (
        projection["phase"] not in ("latest", "offline") or type(projection.get("simulated")) is not bool
        or utc(projection["capturedAt"]) != utc(observation["completed_at_utc"])
        or not same_json_value(projection["orientation"], observation["orientation"])
        or any(key not in projection or projection[key] != value for key, value in expected.items())
    ):
        raise ValueError("The Holodeck projection differs from the archived WANDA observation")
    validate_archive_jpeg(original, image)
    return {
        "phase": projection["phase"], "projection_verified": True, "original_sha256": image["sha256"],
    }


def read_private_session_file(path, limit):
    path = path.absolute()
    if path.stat().st_mode & 0o077:
        raise ValueError("The selected session file must be private")
    return read_archive_file(path, limit)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive_url", help="Exact HTTPS base path ending before /status")
    parser.add_argument("--node-id", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--provenance", choices=("simulated", "physical"), required=True)
    parser.add_argument("--session-file", type=Path, help="Private local file with the authorized Home session value")
    parser.add_argument("--max-image-bytes", type=int, default=DEFAULT_IMAGE_LIMIT)
    parser.add_argument("--holodeck-projection", type=Path, help="wandaObservatory object from the authorized room read")
    parser.add_argument("--holodeck-jpeg", type=Path, help="Full JPEG from the same authorized Holodeck room")
    parser.add_argument("--holodeck-base", help="Exact HTTPS base of the selected Holodeck receiver")
    parser.add_argument("--holodeck-room", help="ID of the room already entered by the authorized operator")
    parser.add_argument("--holodeck-session-file", type=Path, help="Private sessions for the selected Holodeck origin")
    args = parser.parse_args()
    live = (args.holodeck_base, args.holodeck_room, args.holodeck_session_file)
    if bool(args.holodeck_projection) != bool(args.holodeck_jpeg):
        parser.error("Provide both Holodeck files for an offline comparison")
    if any(live) and (not all(live) or args.holodeck_projection):
        parser.error("For a receiving check, select the Holodeck base, room and session file together")
    if args.max_image_bytes < 1:
        parser.error("Select a positive media bound")
    try:
        if args.session_file is None:
            with catch_warnings():
                simplefilter("error", GetPassWarning)
                session = getpass("Authorized Home session: ")
        else:
            session = read_private_session_file(args.session_file, 64).decode("ascii").strip()
        selected = verify_archive_delivery(ArchiveReader(args.archive_url, session), node=args.node_id,
                                           revision=args.revision, provenance=args.provenance,
                                           image_limit=args.max_image_bytes)
        media = selected["image"]
        report = {
            "schema": "wanda.observation-delivery/v1", "node_id": selected["node_id"],
            "capture_id": selected["capture_id"], "observation_revision": args.revision, "provenance": args.provenance,
            "image_sha256": media["sha256"], "width_px": media["width_px"], "height_px": media["height_px"],
            "authorized_wanda_read_verified": True, "anonymous_wanda_reads_denied": True,
        }
        if args.holodeck_projection:
            raw = read_archive_file(args.holodeck_projection.resolve(strict=True), MAX_MANIFEST_BYTES)
            original = read_archive_file(args.holodeck_jpeg.resolve(strict=True), media["byte_count"])
            projection = load_object(raw, "Holodeck projection")
            report["holodeck"] = verify_holodeck_projection(selected, args.revision, projection, original)
            report["holodeck"]["projection_sha256"] = sha256(raw).hexdigest()
        if args.holodeck_base:
            sessions = load_object(read_private_session_file(args.holodeck_session_file, 1024), "Holodeck sessions")
            receiver = HolodeckReader(args.holodeck_base, sessions)
            report["holodeck"] = receiver.verify(selected, args.revision, args.holodeck_room)
    except GetPassWarning:
        parser.exit(1, "Use an interactive terminal or a private --session-file.\n")
    except (OSError, ValueError, TypeError, KeyError, EOFError, HTTPException, Image.DecompressionBombError) as error:
        parser.exit(1, f"{error}\n")
    print(manifest_bytes(report).decode(), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
