"""Loopback WANDA observation fixture and deterministic offline bundle exporter."""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from threading import RLock

import cv2
from flask import Flask, g, request, send_file
import numpy as np

import config
from camera.implementations.mock_camera import MockCamera
from dev_tools.onstepx_command_fixture import JournaledOnStepXFixture
from dev_tools.wanda_motion import SimulatedMountControl
from mount.equatorial_bench import finite_number
from mount.motion_journal import MotionConflict
from utils.observation import CAPTURE_REQUEST_ID, OBSERVATION_ID, OBSERVATORY_PREFIX, SHA256_HEX, manifest_bytes
from web.api_responses import error_response, success_response
from web.app import WandaApp
from web.observation_access import protect_observations

PREFIX = OBSERVATORY_PREFIX
NODE_ID = "wanda-fixture-01"
FIXTURE_ID = "fixed-night-v1"
BASELINE_SESSION = "fixed-night-baseline"
EPOCH = datetime(2025, 11, 28, 3, tzinfo=timezone.utc)
WIDTH, HEIGHT = 640, 480
REQUEST_ID = CAPTURE_REQUEST_ID
MOUNT_STATUS = PREFIX + "/mount"
MOUNT_COMMANDS = MOUNT_STATUS + "/commands"
CONTROL_REVISION = re.compile(r"[a-f0-9]{32}:(?:0|[1-9][0-9]{0,19})")


def utc(when):
    return when.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def render_fixture():
    """Synthetic test pattern with no star-catalog or site coordinates."""
    rng = np.random.default_rng(512)
    y, x = np.indices((HEIGHT, WIDTH))
    distance = np.sqrt(((x - WIDTH / 2) / 1.12) ** 2 + (y - HEIGHT / 2) ** 2)
    glow = np.clip(1 - distance / 230, 0, 1)
    noise = rng.integers(0, 4, (HEIGHT, WIDTH))
    sky = np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8)
    for channel, strength in enumerate((14, 9, 6)):
        sky[:, :, channel] = 3 + noise + glow * strength
    for _ in range(370):
        px, py = int(rng.integers(WIDTH)), int(rng.integers(HEIGHT))
        if distance[py, px] < 228:
            intensity = int(rng.integers(50, 240))
            cv2.circle(sky, (px, py), 1, (intensity,) * 3, -1)
    return sky


def encode_jpeg(frame):
    success, data = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 90])
    if not success:
        raise OSError("JPEG encoding failed")
    return data.tobytes()


def image_ref(name, contents):
    return {
        "path": "media/" + name,
        "mime_type": "image/jpeg",
        "width_px": WIDTH,
        "height_px": HEIGHT,
        "sha256": hashlib.sha256(contents).hexdigest(),
        "byte_count": len(contents),
    }


def observation_revision(observation):
    return hashlib.sha256(manifest_bytes(observation)).hexdigest()


class FixtureCamera(MockCamera):
    """Exercise the capture and session pipeline without opening a camera."""

    def __init__(self, capture_dir):
        super().__init__(str(capture_dir), use_webcam=False)
        self.capture_root = capture_dir.resolve()
        self.lock = RLock()
        self.frame = render_fixture()
        self.exposure_us = 100_000
        self.gain = 2.0
        self.latest = None
        self.count = 0
        self.next_start = EPOCH
        self.image_paths = {}

    def capture_array(self, name="main"):
        return self.frame

    def set_exposure_us(self, value, gain=None):
        with self.lock:
            self.exposure_us = value
            if gain is not None:
                self.gain = gain

    def capture_file(self, filename, name=None):
        target = Path(filename).resolve()
        if not target.is_relative_to(self.capture_root):
            raise ValueError("Fixture captures must remain inside the temporary capture directory")
        with self.lock:
            data = encode_jpeg(self.frame)
            with target.open("xb") as image:
                image.write(data)
            sequence = self.count + 1
            capture_id = f"{NODE_ID}-{sequence:06d}"
            started = self.next_start
            completed = started + timedelta(microseconds=self.exposure_us)
            session_id = None if target.parent == self.capture_root else target.parent.name
            observation = {
                "schema": "wanda.observation/v1",
                "node_id": NODE_ID,
                "capture_id": capture_id,
                "session_id": session_id,
                "state": "completed",
                "started_at_utc": utc(started),
                "completed_at_utc": utc(completed),
                "exposure_us": self.exposure_us,
                "analogue_gain": self.gain,
                "orientation": {
                    "pixel_origin": "top-left",
                    "pixel_x": "right",
                    "pixel_y": "down",
                    "mirrored": False,
                    "sky_solution": None,
                },
                "image": image_ref(capture_id + ".jpg", data),
                "provenance": {
                    "kind": "simulated",
                    "fixture_id": FIXTURE_ID,
                    "clock": "scripted-utc",
                    "controls": "simulated-values",
                    "optics": "synthetic-all-sky-layout",
                },
            }
            self.image_paths[capture_id + ".jpg"] = target
            self.latest = observation
            self.count = sequence
            self.next_start = max(started + timedelta(seconds=1), completed)
            return observation

    def capture_manual(self):
        with self.lock:
            self.capture_status = "Capturing"
            try:
                observation = self.capture_file(self.get_next_capture_filename())
            except Exception:
                self.capture_status = "Capture failed"
                raise
            self.capture_status = "Capture complete"
            return observation

    def capture_still(self):
        self.capture_manual()
        return True


def register_mount_routes(app, motion):
    serial_fixture = type(motion) is JournaledOnStepXFixture

    @app.get(MOUNT_STATUS)
    def mount_status():
        try:
            return success_response({"node_id": NODE_ID, **motion.status()})
        except sqlite3.Error:
            return error_response(code="MOTION_JOURNAL_UNAVAILABLE", message="Motion journal unavailable", http_status=503)

    if motion.has_command_journal:
        @app.get(MOUNT_COMMANDS)
        def mount_command_status():
            operation_id = request.args.get("operation_id", "")
            if (
                set(request.args) != {"operation_id"} or len(request.args.getlist("operation_id")) != 1
                or not REQUEST_ID.fullmatch(operation_id)
            ):
                return error_response(code="BAD_MOTION_REQUEST", message="Expected one operation ID")
            try:
                state = motion.command_status(NODE_ID, g.observation_actor, operation_id)
            except sqlite3.Error:
                return error_response(code="MOTION_JOURNAL_UNAVAILABLE", message="Motion journal unavailable", http_status=503)
            if state is None:
                return error_response(code="MOTION_NOT_FOUND", message="No motion matches this operation ID", http_status=404)
            return success_response(state)

    @app.post(MOUNT_COMMANDS)
    def mount_command():
        command = request.get_json(silent=True)
        if not isinstance(command, dict):
            return error_response(code="BAD_MOTION_REQUEST", message="Expected a mount command object")

        fields = {"node_id", "operation", "operation_id", "calibration_revision", "control_revision"}
        operation = command.get("operation")
        if operation == "slew":
            fields.add("target")
        if set(command) != fields or operation not in ("slew", "track", "stop"):
            return error_response(code="BAD_MOTION_REQUEST", message="Unknown mount operation or command fields")
        if command["node_id"] != NODE_ID or any(
            not isinstance(command[key], str) or not pattern.fullmatch(command[key])
            for key, pattern in (
                ("operation_id", REQUEST_ID), ("calibration_revision", SHA256_HEX), ("control_revision", CONTROL_REVISION),
            )
        ):
            return error_response(code="BAD_MOTION_REQUEST", message="Invalid node, operation ID or revision")
        if operation == "slew":
            target = command["target"]
            if serial_fixture:
                if (
                    not isinstance(target, dict) or set(target) != {"id"}
                    or not isinstance(target["id"], str) or not OBSERVATION_ID.fullmatch(target["id"])
                ):
                    return error_response(code="BAD_MOTION_REQUEST", message="Expected one locally vetted target ID")
            elif (
                not isinstance(target, dict) or set(target) != {"ra_deg", "dec_deg"}
                or not all(finite_number(degrees) for degrees in target.values())
            ):
                return error_response(code="BAD_MOTION_REQUEST", message="Expected finite mechanical RA and DEC angles")

        try:
            receipt, created = motion.command(g.observation_actor, command)
        except MotionConflict as error:
            return error_response(code=error.code, message=str(error), http_status=409)
        except sqlite3.Error:
            return error_response(code="MOTION_JOURNAL_UNAVAILABLE", message="Motion journal unavailable", http_status=503)
        return success_response(receipt, http_status=201 if created else 200)


def create_fixture(capture_dir, *, authorize=None, motion=None):
    if not config.LOCAL_MODE or os.environ.get("MOCK_MOUNT") != "1":
        raise RuntimeError("The observation fixture requires WANDA_LOCAL=1 and MOCK_MOUNT=1")
    if motion is not None:
        if type(motion) not in (SimulatedMountControl, JournaledOnStepXFixture) or not callable(authorize):
            raise ValueError("The mount fixture requires simulated motion and server-side authorization")
        if type(motion) is JournaledOnStepXFixture and motion.node_id != NODE_ID:
            raise ValueError("The serial motion fixture must match the observation node")

    camera = FixtureCamera(capture_dir)
    camera.initialize()
    camera.start()
    wanda = WandaApp(camera=camera)
    app = Flask(__name__, static_folder=None)
    app.config["TRUSTED_HOSTS"] = ["127.0.0.1", "localhost"]
    if authorize is not None:
        writes = {PREFIX + "/capture": "capture"}
        reads = {}
        if motion is not None:
            writes[MOUNT_COMMANDS] = "motion"
            if motion.has_command_journal:
                reads[MOUNT_COMMANDS] = "motion"
        protect_observations(app, NODE_ID, writes, authorize, read_operations=reads)
    if motion is not None:
        register_mount_routes(app, motion)

    preview_dir = capture_dir / "preview"
    preview_dir.mkdir()
    frames = []
    for index in range(3):
        name = f"preview-{index + 1:02d}.jpg"
        data = encode_jpeg(np.roll(camera.frame, 3 * index, axis=1))
        path = preview_dir / name
        path.write_bytes(data)
        camera.image_paths[name] = path
        frames.append({"offset_ms": 250 * index, "image": image_ref(name, data)})
    preview = {
        "schema": "wanda.preview/v1",
        "node_id": NODE_ID,
        "provenance": "simulated",
        "duration_ms": 750,
        "frames": frames,
    }
    captures = {}

    @app.get(PREFIX + "/status")
    def observation_status():
        session_status = wanda.session_controller.get_session_status()
        with camera.lock:
            latest = camera.latest
        status = {
            "schema": "wanda.node-status/v1",
            "node_id": NODE_ID,
            "mode": "fixture",
            "camera_ready": camera.started,
            "latest_capture_id": latest["capture_id"] if latest else None,
            "session": {
                "id": session_status["name"] or None,
                "state": session_status["status"],
                "completed_images": session_status["images_captured"],
                "total_images": session_status["total_images"],
            },
        }
        if authorize is not None:
            status["observation_revision"] = observation_revision(latest)
        return success_response(status)

    @app.get(PREFIX + "/latest")
    def latest_observation():
        with camera.lock:
            latest = camera.latest
        if latest is None:
            return error_response(code="NO_COMPLETED_CAPTURE", message="No completed capture", http_status=404)
        return success_response(latest)

    @app.get(PREFIX + "/preview")
    def short_preview():
        return success_response(preview)

    @app.get(PREFIX + "/media/<name>")
    def observation_media(name):
        with camera.lock:
            path = camera.image_paths.get(name)
        if path is None:
            return error_response(code="UNKNOWN_MEDIA", message="Unknown observation image", http_status=404)
        return send_file(path, mimetype="image/jpeg", conditional=True)

    @app.post(PREFIX + "/capture")
    def capture_observation():
        payload = request.get_json(silent=True)
        fields = {"request_id"} if authorize is None else {"node_id", "request_id", "observed_revision"}
        if not isinstance(payload, dict) or set(payload) != fields:
            return error_response(code="BAD_CAPTURE_REQUEST", message="Unexpected capture fields")
        request_id = payload["request_id"]
        if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
            return error_response(code="BAD_CAPTURE_REQUEST", message="Invalid request_id")
        expected = payload.get("observed_revision")
        if authorize is not None and (
            payload["node_id"] != NODE_ID or not isinstance(expected, str) or not SHA256_HEX.fullmatch(expected)
        ):
            return error_response(code="BAD_CAPTURE_REQUEST", message="Invalid node or observation revision")
        key = (getattr(g, "observation_actor", None), request_id)
        with camera.lock:
            if key in captures:
                revision, result = captures[key]
                if expected != revision:
                    return error_response(code="CAPTURE_REQUEST_CONFLICT", message="Request ID already used with another revision", http_status=409)
                return success_response(result)
            if expected is not None and expected != observation_revision(camera.latest):
                return error_response(code="OBSERVATION_CHANGED", message="Read current observation status before capturing", http_status=409)
            try:
                result = camera.capture_manual()
            except OSError:
                app.logger.exception("Fixture capture failed")
                return error_response(code="CAPTURE_FAILED", message="Fixture capture failed", http_status=500)
            captures[key] = (expected, result)
        return success_response(result, http_status=201)

    return wanda, app


def run_baseline(wanda):
    """Exercise the native fixed-camera session API with two simulated frames."""
    client = wanda.app.test_client()
    response = client.post("/api/session/start", json={
        "name": BASELINE_SESSION, "total_images": 2,
        "enable_tracking": False, "use_current_settings": True,
    })
    if response.status_code != 200:
        raise RuntimeError(f"Baseline session did not start: {response.get_data(as_text=True)}")
    worker = wanda.session_controller.session_thread
    worker.join(timeout=10)
    status = wanda.session_controller.get_session_status()
    if worker.is_alive() or status["status"] != "completed" or status["images_captured"] != 2:
        raise RuntimeError(f"Baseline session did not complete: {status}")


def export_baseline(output):
    """Record one two-frame fixed-camera session through the existing API."""
    with tempfile.TemporaryDirectory(prefix="wanda-observation-") as root:
        wanda, app = create_fixture(Path(root))
        try:
            run_baseline(wanda)
            client = app.test_client()
            status = client.get(PREFIX + "/status").get_json()["data"]
            latest = client.get(PREFIX + "/latest").get_json()["data"]
            preview = client.get(PREFIX + "/preview").get_json()["data"]
            references = [latest["image"], *(frame["image"] for frame in preview["frames"])]
            assets = {}
            for ref in references:
                response = client.get(PREFIX + "/" + ref["path"])
                data = response.get_data()
                response.close()
                if response.status_code != 200 or hashlib.sha256(data).hexdigest() != ref["sha256"]:
                    raise OSError(f"Fixture image readback failed: {ref['path']}")
                assets[ref["path"]] = data
            output.mkdir(parents=True, exist_ok=False)
            (output / "media").mkdir()
            for name, data in (("status", status), ("latest", latest), ("preview", preview)):
                (output / f"{name}.json").write_bytes(manifest_bytes(data))
            for path, data in assets.items():
                (output / path).write_bytes(data)
        finally:
            wanda.cleanup()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export", type=Path, help="Generate an offline baseline in a new directory")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    if args.export:
        export_baseline(args.export)
    else:
        with tempfile.TemporaryDirectory(prefix="wanda-observation-") as root:
            wanda, app = create_fixture(Path(root))
            try:
                run_baseline(wanda)
                app.run(host="127.0.0.1", port=config.PORT, use_reloader=False)
            finally:
                wanda.cleanup()
