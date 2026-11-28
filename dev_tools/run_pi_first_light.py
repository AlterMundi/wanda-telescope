"""Run a two-frame WANDA session locally on the selected Raspberry Pi sensor."""

import argparse
from datetime import datetime, timezone
from functools import partial
from hashlib import sha256
import os
from pathlib import Path
from threading import Event

from PIL import Image

from camera.pi_still import STILL_PRIVATE_PREFIX, parse_still_mode, positive_gain, positive_integer
from dev_tools.check_pi_camera import MAX_LISTING_BYTES, select_camera
from dev_tools.export_pi_observation import export_pi_observation, load_object, select_provenance, selected_coverage
from session.controller import SessionController
from utils.observation import OBSERVATION_ID, manifest_bytes
from utils.observation_files import read_archive_file


FRAME_COUNT = 2
REPORT_NAME = "first-light-report.json"


def open_pi_camera(directory, *, camera_id=None, still_mode=None):
    try:
        from camera.implementations.pi_camera import PiCamera
    except ImportError as error:
        raise RuntimeError("Install the Raspberry Pi camera system bindings in this environment") from error
    return PiCamera(
        capture_dir=str(directory),
        camera_id=camera_id if camera_id is not None else os.environ.get("WANDA_PI_CAMERA_ID"),
        still_mode=still_mode if still_mode is not None else parse_still_mode(os.environ.get("WANDA_PI_STILL_MODE")),
    )


def utc_now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def record_session(directory, session_id, expected_sensor, exposure_us, gain, report, camera_factory):
    camera = None
    session = None
    finished = Event()

    def on_session_event(name, data):
        if name == "session_error" and "error" in data:
            report["issues"].append(data["error"])
        if name in ("session_error", "session_complete") and data.get("running") is False:
            finished.set()

    try:
        camera = camera_factory(directory)
        selected_mode = getattr(camera, "selected_still_mode", None)
        if selected_mode is not None:
            report["selected_still_mode"] = list(selected_mode)
        camera.initialize()
        model = camera.sensor_model
        report["opened_sensor_model"] = model
        report["opened_camera_id"] = camera.opened_camera_id
        if not model or model.casefold() != expected_sensor.casefold():
            raise ValueError("The opened sensor does not match the selected sensor")
        native = report.get("native_camera_selection")
        if native is not None and (
            camera.opened_camera_id != native["camera_id"] or report.get("selected_still_mode") != native["selected_still_mode"]
        ):
            raise ValueError("The opened camera and selected still mode must match the native inventory")
        camera.set_exposure_us(exposure_us, gain=gain)
        # The regular session controller supplies the still capture pipeline.
        # This bench uses fixed optics and never constructs a mount adapter.
        session = SessionController(camera, mount=None, base_capture_dir=str(directory), event_callback=on_session_event)
        session.start_session(session_id, total_images=FRAME_COUNT, use_current_settings=True, enable_tracking=False)
        finished.wait()
        session.session_thread.join()
    except KeyboardInterrupt:
        if session is not None and session.session_thread is not None:
            session.stop_session()
            session.session_thread.join()
        report["issues"].append("Session interrupted by the operator")
    except Exception as error:
        report["issues"].append(str(error))
    finally:
        if session is not None:
            status = session.get_session_status()
            report["session"] = {key: status[key] for key in ("status", "images_captured", "total_images")}
        if camera is not None:
            try:
                camera.cleanup()
            except Exception as error:
                report["issues"].append(f"Camera cleanup failed: {error}")


def verify_frames(directory, *, node_id, session_id, source, exposure_us, report):
    archives = directory / "observations"
    archives.mkdir(mode=0o700)
    for number in range(1, FRAME_COUNT + 1):
        image = directory / session_id / f"image_{number:04d}.jpg"
        sidecar = image.with_name(f"{STILL_PRIVATE_PREFIX}{image.name}.json")
        if not image.exists() and not sidecar.exists():
            continue
        bundle = archives / image.stem
        try:
            observation = export_pi_observation(image, bundle, node_id=node_id, session_id=session_id, source=source)
        except (OSError, ValueError, OverflowError, Image.DecompressionBombError) as error:
            report["issues"].append(f"{image.name}: {error}")
            continue
        measured = observation["exposure_us"]
        tolerance = max(1_000, exposure_us // 100)
        report["frames"].append({
            "bundle": str(bundle.relative_to(directory)),
            "manifest_sha256": sha256((bundle / "latest.json").read_bytes()).hexdigest(),
            "capture_id": observation["capture_id"],
            "started_at_utc": observation["started_at_utc"], "completed_at_utc": observation["completed_at_utc"],
            "exposure_us": measured, "analogue_gain": observation["analogue_gain"], "image": observation["image"],
            "pi_imaging": observation.get("pi_imaging"),
            "coverage_report_sha256": observation["provenance"].get("coverage_report_sha256"),
            "exposure_within_tolerance": None if measured is None else abs(measured - exposure_us) <= tolerance,
        })


def run_first_light(directory, *, source, node_id, session_id, exposure_us, gain,
                    camera_factory=open_pi_camera, native_selection=None):
    provenance = select_provenance(source)
    field_of_view, _ = selected_coverage(source)
    if provenance["kind"] != "physical" or type(source.get("mirrored", False)) is not bool:
        raise ValueError("Select the local physical camera, lens, clock source and image orientation")
    if not all(isinstance(value, str) and OBSERVATION_ID.fullmatch(value) for value in (node_id, session_id)):
        raise ValueError("Select valid node and session IDs")
    if session_id in {"observations", REPORT_NAME}:
        raise ValueError("The session ID conflicts with the first-light output names")
    if positive_integer(exposure_us) is None or positive_gain(gain) is None:
        raise ValueError("Select a positive exposure in microseconds and finite analogue gain")
    if native_selection is not None:
        if native_selection["sensor"].casefold() != provenance["sensor"].casefold():
            raise ValueError("The selected native inventory sensor does not match the source information")
        camera_factory = partial(camera_factory, camera_id=native_selection["camera_id"],
                                 still_mode=tuple(native_selection["selected_still_mode"]))
    directory = Path(directory).resolve()
    directory.mkdir(mode=0o700, exist_ok=False)
    report = {
        "schema": "wanda.pi-first-light-run/v1", "node_id": node_id, "session_id": session_id,
        "source": provenance, "field_of_view": field_of_view, "tracking_enabled": False,
        "opened_sensor_model": None, "opened_camera_id": None, "run_started_at_utc": utc_now(),
        "requested_exposure_us": exposure_us, "requested_analogue_gain": gain,
        "frames": [], "session": None, "issues": [],
    }
    if native_selection is not None:
        report["native_camera_selection"] = {
            key: native_selection[key] for key in ("listing_sha256", "rpicam_index", "camera_id", "sensor", "selected_still_mode")
        }
    record_session(directory, session_id, provenance["sensor"], exposure_us, gain, report, camera_factory)
    verify_frames(directory, node_id=node_id, session_id=session_id, source=source, exposure_us=exposure_us, report=report)
    status, frames = report["session"], report["frames"]
    if status is None or status["status"] != "completed" or status["images_captured"] != FRAME_COUNT or len(frames) != FRAME_COUNT:
        report["issues"].append("Both completed stills and their matching evidence are required")
    for frame in frames:
        if frame["exposure_us"] is None or frame["analogue_gain"] is None:
            report["issues"].append(f'{frame["capture_id"]}: same-frame exposure or gain unavailable')
        elif not frame["exposure_within_tolerance"]:
            report["issues"].append(f'{frame["capture_id"]}: measured exposure differs from the selected exposure')
    report["session_verified"] = not report["issues"]
    report["run_finished_at_utc"] = utc_now()
    staged = directory / f".{REPORT_NAME}.tmp"
    staged.write_bytes(manifest_bytes(report))
    staged.replace(directory / REPORT_NAME)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="New local output directory")
    parser.add_argument("--source-info", required=True, type=Path)
    parser.add_argument("--node-id", required=True)
    parser.add_argument("--session-id", default="first-light")
    parser.add_argument("--exposure-us", required=True, type=int)
    parser.add_argument("--gain", required=True, type=float)
    parser.add_argument("--rpicam-listing", type=Path, help="Bind the run to the saved native camera inventory")
    args = parser.parse_args()
    try:
        source = load_object(args.source_info.read_bytes(), "Source information")
        selection = None
        if args.rpicam_listing is not None:
            mode = parse_still_mode(os.environ.get("WANDA_PI_STILL_MODE"))
            if mode is None:
                raise ValueError("Select WANDA_PI_STILL_MODE when binding the session to a native listing")
            raw = read_archive_file(args.rpicam_listing.resolve(strict=True), MAX_LISTING_BYTES)
            selection = select_camera(raw, os.environ.get("WANDA_PI_CAMERA_ID"), mode)
        report = run_first_light(args.directory, source=source, node_id=args.node_id, session_id=args.session_id,
                                exposure_us=args.exposure_us, gain=args.gain, native_selection=selection)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(args.directory.resolve() / REPORT_NAME)
    return 0 if report["session_verified"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
