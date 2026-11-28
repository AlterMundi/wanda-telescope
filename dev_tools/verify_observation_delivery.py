"""Verify one pinned observation as delivered to WANDA and Holodeck readers."""

import argparse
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


class ArchiveReader:
    def __init__(self, url, session):
        target = urlsplit(url)
        if (
            target.scheme != "https" or not target.hostname or target.port == 0 or target.username is not None
            or target.password is not None or not ARCHIVE_PATH.fullmatch(target.path)
            or any(not 33 <= ord(char) <= 126 or char in "\\?#" for char in url)
        ):
            raise ValueError("Select an exact HTTPS archive base path without credentials")
        if not isinstance(session, str) or not SESSION_TOKEN.fullmatch(session):
            raise ValueError("Use one valid Home session")
        self.target = target
        self.session = session

    def read(self, resource, *, revision, limit, content_type):
        path = self.target.path.rstrip("/") + "/" + resource
        for auth in (False, True):
            connection = HTTPSConnection(self.target.hostname, self.target.port, timeout=10)
            headers = {"Accept": content_type}
            if auth:
                headers["Cookie"] = f"{COOKIE}={self.session}"
            if revision:
                headers[OBSERVATION_REVISION_HEADER] = revision
            try:
                connection.request("GET", path, headers=headers)
                reply = connection.getresponse()
                served_revision = reply.getheader(OBSERVATION_REVISION_HEADER)
                if not auth:
                    if reply.status not in (401, 403) or served_revision is not None:
                        raise ValueError(f"The anonymous {resource} request did not receive a private denial")
                    continue
                if reply.status != 200:
                    raise ValueError(f"The authorized {resource} request returned HTTP {reply.status}")
                cache = {item.strip().lower() for item in reply.getheader("Cache-Control", "").split(",")}
                if not {"private", "no-store"} <= cache:
                    raise ValueError("The authorized archive response is missing private, no-store caching")
                if reply.getheader("Content-Type", "").split(";")[0].strip().lower() != content_type:
                    raise ValueError(f"The authorized {resource} response has an unexpected media type")
                body = reply.read(limit + 1)
                if len(body) > limit:
                    raise ValueError("The archive response exceeds its selected bound")
                return served_revision, body
            finally:
                connection.close()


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
        or manifest_bytes(projection["orientation"]) != manifest_bytes(observation["orientation"])
        or any(key not in projection or projection[key] != value for key, value in expected.items())
    ):
        raise ValueError("The Holodeck projection differs from the archived WANDA observation")
    validate_archive_jpeg(original, image)
    return {
        "phase": projection["phase"], "projection_verified": True, "original_sha256": image["sha256"],
    }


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
    args = parser.parse_args()
    if bool(args.holodeck_projection) != bool(args.holodeck_jpeg) or args.max_image_bytes < 1:
        parser.error("Provide both Holodeck files for comparison and a positive media bound")
    try:
        if args.session_file is None:
            with catch_warnings():
                simplefilter("error", GetPassWarning)
                session = getpass("Authorized Home session: ")
        else:
            path = args.session_file.absolute()
            if path.stat().st_mode & 0o077:
                raise ValueError("The selected Home session file must be private")
            session = read_archive_file(path, 64).decode("ascii").strip()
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
    except GetPassWarning:
        parser.exit(1, "Use an interactive terminal or a private --session-file.\n")
    except (OSError, ValueError, TypeError, KeyError, EOFError, HTTPException, Image.DecompressionBombError) as error:
        parser.exit(1, f"{error}\n")
    print(manifest_bytes(report).decode(), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
