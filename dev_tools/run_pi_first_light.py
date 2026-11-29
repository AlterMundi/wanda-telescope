"""Run a two-frame WANDA session locally on the selected Raspberry Pi sensor."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import partial
from hashlib import sha256
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from PIL import Image

from camera.pi_still import (
    STILL_PRIVATE_PREFIX, lens_position_dioptres, parse_still_mode, positive_gain, positive_integer, select_focus_dioptres,
)
from dev_tools.check_pi_camera import MAX_LISTING_BYTES, NATIVE_ARGS, capture_inventory, select_camera
from dev_tools.export_pi_observation import (
    MAX_COVERAGE_BYTES, load_object, publish_pi_observation, read_verified_pi_still, select_provenance, selected_coverage,
)
from dev_tools.pi_clock import assess_clock, sample_clock
from session.controller import SessionController
from utils.observation import OBSERVATION_ID, manifest_bytes
from utils.observation_files import read_archive_file, sync_path


FRAME_COUNT = 2
DEFAULT_RELATIVE_GAIN_TOLERANCE = 0.01
REPORT_NAME = "first-light-report.json"
ADMISSION = ".wanda-first-light-admission.json"
COVERAGE = ".wanda-first-light-coverage.json"
LOCK = ".wanda-first-light.lock"
MAX_RECORD_BYTES = 64 * 1024
NATIVE_LISTING = ".wanda-rpicam-listing.txt"
NATIVE_MESSAGES = ".wanda-rpicam-stderr.txt"
NATIVE_SELECTION_FIELDS = ("listing_sha256", "rpicam_index", "camera_id", "sensor", "selected_still_mode")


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


def commit_bytes(path, data):
    with TemporaryDirectory(prefix=".first-light-write-", dir=path.parent) as folder:
        staged = Path(folder) / "record"
        staged.write_bytes(data)
        staged.chmod(0o600)
        sync_path(staged)
        staged.rename(path)
        sync_path(path.parent)


@contextmanager
def hold_run(directory, *, new=False):
    from fcntl import LOCK_EX, LOCK_NB, flock

    with (directory / LOCK).open("xb" if new else "rb") as handle:
        try:
            flock(handle, LOCK_EX | LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("The first-light capture or recovery still owns this run") from error
        yield


def sync_capture(directory, session_id, number):
    image = directory / session_id / f"image_{number:04d}.jpg"
    sidecar = image.with_name(f"{STILL_PRIVATE_PREFIX}{image.name}.json")
    raw = sidecar.with_suffix(".dng")
    sync_path(image)
    if raw.is_file():
        sync_path(raw)
    sync_path(sidecar)
    sync_path(image.parent)
    sync_path(directory)


def record_session(directory, session_id, expected_sensor, exposure_us, gain, report, camera_factory, source):
    camera = None
    session = None
    finished = Event()

    def on_session_event(name, data):
        if name == "session_progress":
            try:
                sync_capture(directory, session_id, data["images_captured"])
            except OSError as error:
                report["issues"].append(f"Could not flush still evidence to disk: {error}")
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
        if "requested_lens_position_dioptres" in report:
            camera.select_fixed_focus(report["requested_lens_position_dioptres"])
        camera.set_exposure_us(exposure_us, gain=gain)
        commit_bytes(directory / ADMISSION, manifest_bytes({
            "schema": "wanda.pi-first-light-admission/v1", "report": report, "source_info": source,
        }))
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


def assess_analogue_gain(report, measured):
    if "analogue_gain_tolerance" not in report:
        return None  # Earlier runs did not select a gain tolerance.
    target = report["requested_analogue_gain"]
    tolerance = report["analogue_gain_tolerance"]
    if positive_gain(target) is None or type(tolerance) not in (int, float) or not 0 <= tolerance < target:
        raise ValueError("Select a nonnegative analogue gain tolerance smaller than the requested gain")
    if positive_gain(measured) is None:
        return None
    return target - tolerance <= measured <= target + tolerance


def assess_fixed_focus(report, measured):
    target = select_focus_dioptres(report["requested_lens_position_dioptres"])
    measured = lens_position_dioptres(measured)
    return measured is not None and measured == target


def verify_frames(directory, *, node_id, session_id, source, exposure_us, report, recovering=False):
    archives = directory / "observations"
    archives.mkdir(mode=0o700, exist_ok=True)
    sync_path(directory)
    for number in range(1, FRAME_COUNT + 1):
        image = directory / session_id / f"image_{number:04d}.jpg"
        sidecar = image.with_name(f"{STILL_PRIVATE_PREFIX}{image.name}.json")
        if not image.exists() and not sidecar.exists():
            continue
        bundle = archives / image.stem
        try:
            if recovering:
                validate_interrupted_still(image, sidecar, report)
            observation, revision = publish_pi_observation(image, bundle, node_id=node_id, session_id=session_id, source=source)
        except (OSError, ValueError, TypeError, OverflowError, Image.DecompressionBombError) as error:
            report["issues"].append(f"{image.name}: {error}")
            continue
        measured = observation["exposure_us"]
        measured_gain = observation["analogue_gain"]
        tolerance = max(1_000, exposure_us // 100)
        frame = {
            "bundle": str(bundle.relative_to(directory)),
            "manifest_sha256": revision,
            "capture_id": observation["capture_id"],
            "started_at_utc": observation["started_at_utc"], "completed_at_utc": observation["completed_at_utc"],
            "exposure_us": measured, "analogue_gain": measured_gain, "image": observation["image"],
            "pi_imaging": observation.get("pi_imaging"),
            "coverage_report_sha256": observation["provenance"].get("coverage_report_sha256"),
            "exposure_within_tolerance": None if measured is None else abs(measured - exposure_us) <= tolerance,
            "analogue_gain_within_tolerance": assess_analogue_gain(report, measured_gain),
        }
        if "lens_position_dioptres" in observation:
            frame["lens_position_dioptres"] = observation["lens_position_dioptres"]
        if "requested_lens_position_dioptres" in report:
            frame["fixed_focus_verified"] = assess_fixed_focus(report, frame.get("lens_position_dioptres"))
        report["frames"].append(frame)


def validate_interrupted_still(image, sidecar, report):
    if image.resolve(strict=True) != image or sidecar.resolve(strict=True) != sidecar:
        raise ValueError("Use the original files at their retained first-light paths")
    _, record, _, _ = read_verified_pi_still(image)
    expected = {"exposure_mode": "manual", "exposure_us": report["requested_exposure_us"],
                "analogue_gain": report["requested_analogue_gain"]}
    imaging = record.get("pi_imaging")
    if (record.get("requested") != expected or not isinstance(imaging, dict)
            or imaging.get("sensor_model") != report["opened_sensor_model"]
            or record.get("requested_lens_position_dioptres") != report.get("requested_lens_position_dioptres")):
        raise ValueError("The saved still does not match the admitted manual settings and opened sensor")
    selected_mode = report.get("selected_still_mode")
    if selected_mode is not None and (
        imaging.get("sensor_output_size_px"), imaging.get("sensor_bit_depth")
    ) != (selected_mode[:2], selected_mode[2]):
        raise ValueError("The saved still does not match the admitted sensor mode")


def finalize(directory, report):
    status, frames = report["session"], report["frames"]
    if status is None or status["status"] != "completed" or status["images_captured"] != FRAME_COUNT or len(frames) != FRAME_COUNT:
        report["issues"].append("Both completed stills and their matching evidence are required")
    for frame in frames:
        if frame["exposure_us"] is None or frame["analogue_gain"] is None:
            report["issues"].append(f'{frame["capture_id"]}: same-frame exposure or gain unavailable')
        if frame["exposure_within_tolerance"] is False:
            report["issues"].append(f'{frame["capture_id"]}: measured exposure differs from the selected exposure')
        if frame["analogue_gain_within_tolerance"] is False:
            report["issues"].append(f'{frame["capture_id"]}: measured analogue gain differs from the selected gain')
        if frame.get("fixed_focus_verified") is False:
            report["issues"].append(f'{frame["capture_id"]}: the saved still did not verify the requested focus position')
    clock = report.get("clock_check")
    if clock is not None:
        clock["state"] = assess_clock(clock, frames)
        if clock["state"] != "verified":
            report["issues"].append(f'First-light clock check did not pass ({clock["state"]})')
    report["session_verified"] = not report["issues"]
    if report.get("recovered_from_interrupted_run"):
        report["run_finished_at_utc"] = None
        report["recovered_at_utc"] = utc_now()
    else:
        report["run_finished_at_utc"] = utc_now()
    commit_bytes(directory / REPORT_NAME, manifest_bytes(report))
    return report


def local_source(directory, source, *, copy_coverage=False):
    selected = dict(source)
    coverage = selected.get("coverage_report")
    if coverage is not None:
        destination = directory / COVERAGE
        if copy_coverage:
            raw = read_archive_file(Path(coverage["path"]).resolve(strict=True), MAX_COVERAGE_BYTES)
            if sha256(raw).hexdigest() != coverage["sha256"]:
                raise ValueError("Coverage report changed before first-light admission")
            commit_bytes(destination, raw)
        selected["coverage_report"] = {"path": str(destination), "sha256": coverage["sha256"]}
    return selected


def retain_native_inventory(directory, stdout, inventory=None):
    commit_bytes(directory / NATIVE_LISTING, stdout)
    record = {"source": "saved-listing", "stdout": NATIVE_LISTING, "stdout_sha256": sha256(stdout).hexdigest()}
    if inventory is not None:
        commit_bytes(directory / NATIVE_MESSAGES, inventory.stderr)
        record.update({
            "source": "local-command", "executable": inventory.executable, "arguments": list(NATIVE_ARGS),
            "outcome": inventory.outcome,
            "exit_code": inventory.exit_code, "stderr": NATIVE_MESSAGES, "stderr_sha256": sha256(inventory.stderr).hexdigest(),
        })
        if inventory.launch_error is not None:
            record["launch_error"] = inventory.launch_error
    return record


def verify_retained_inventory(directory, report):
    recorded = report.get("native_inventory")
    if recorded is None:
        return
    selected = report["native_camera_selection"]
    raw = read_archive_file(directory / NATIVE_LISTING, MAX_LISTING_BYTES)
    if recorded["stdout"] != NATIVE_LISTING or recorded["stdout_sha256"] != sha256(raw).hexdigest():
        raise ValueError("The retained camera inventory does not match first-light admission")
    current = select_camera(raw, selected["camera_id"], tuple(selected["selected_still_mode"]))
    if any(selected[key] != current[key] for key in NATIVE_SELECTION_FIELDS):
        raise ValueError("The retained camera inventory does not match first-light admission")
    if recorded["source"] == "local-command":
        messages = read_archive_file(directory / NATIVE_MESSAGES, MAX_LISTING_BYTES)
        if (
            recorded["stderr"] != NATIVE_MESSAGES or recorded["stderr_sha256"] != sha256(messages).hexdigest()
            or recorded["arguments"] != list(NATIVE_ARGS)
            or recorded["outcome"] != "exited" or type(recorded["exit_code"]) is not int or recorded["exit_code"] != 0
        ):
            raise ValueError("The retained native command result does not match first-light admission")
    elif recorded["source"] != "saved-listing":
        raise ValueError("Unknown first-light inventory source")


def recover_first_light(directory):
    directory = Path(directory).resolve(strict=True)
    with hold_run(directory):
        result_path = directory / REPORT_NAME
        if result_path.exists():
            return load_object(read_archive_file(result_path, MAX_RECORD_BYTES), "Existing first-light report")
        raw = read_archive_file(directory / ADMISSION, MAX_RECORD_BYTES)
        admission = load_object(raw, "First-light admission")
        report = admission["report"]
        if not isinstance(report, dict):
            raise ValueError("The run needs its original first-light report fields")
        source = local_source(directory, admission["source_info"])
        provenance = select_provenance(source)
        coverage, _ = selected_coverage(source)
        sensor = report.get("opened_sensor_model")
        mode = report.get("selected_still_mode")
        native = report.get("native_camera_selection")
        if (
            admission["schema"] != "wanda.pi-first-light-admission/v1" or report["schema"] != "wanda.pi-first-light-run/v1"
            or report["tracking_enabled"] is not False or report["source"] != provenance or report["field_of_view"] != coverage
            or provenance["kind"] != "physical" or not isinstance(sensor, str) or sensor.casefold() != provenance["sensor"].casefold()
            or not isinstance(report["opened_camera_id"], str) or not report["opened_camera_id"].strip()
            or (mode is not None and (not isinstance(mode, list) or len(mode) != 3 or not all(map(positive_integer, mode))))
            or (native is not None and (native["camera_id"] != report["opened_camera_id"] or mode != native["selected_still_mode"]))
            or any(not isinstance(report[key], str) or not OBSERVATION_ID.fullmatch(report[key])
                   for key in ("node_id", "session_id")) or report["session_id"] in {"observations", REPORT_NAME}
            or positive_integer(report["requested_exposure_us"]) is None
            or positive_gain(report["requested_analogue_gain"]) is None
        ):
            raise ValueError("Select an interrupted run with its original camera admission and settings")
        assess_analogue_gain(report, None)
        if "requested_lens_position_dioptres" in report:
            assess_fixed_focus(report, None)
        verify_retained_inventory(directory, report)
        report.update(frames=[], session=None, recovered_from_interrupted_run=True, admission_sha256=sha256(raw).hexdigest(),
                      issues=["The capture process ended without committing its session report"])
        verify_frames(directory, node_id=report["node_id"], session_id=report["session_id"], source=source,
                      exposure_us=report["requested_exposure_us"], report=report, recovering=True)
        return finalize(directory, report)


def run_first_light(directory, *, source, node_id, session_id, exposure_us, gain,
                    camera_factory=open_pi_camera, native_selection=None, native_listing=None,
                    probe_native=False, camera_id=None, still_mode=None, max_clock_shift_ms=None, gain_tolerance=None,
                    focus_dioptres=None):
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
    gain_settings = {
        "requested_analogue_gain": gain,
        "analogue_gain_tolerance": gain * DEFAULT_RELATIVE_GAIN_TOLERANCE if gain_tolerance is None else gain_tolerance,
    }
    assess_analogue_gain(gain_settings, None)
    if focus_dioptres is not None:
        focus_dioptres = select_focus_dioptres(focus_dioptres)
    if max_clock_shift_ms is not None and positive_integer(max_clock_shift_ms) is None:
        raise ValueError("Select a positive maximum clock offset change in milliseconds")
    if probe_native and (native_selection is not None or native_listing is not None or still_mode is None):
        raise ValueError("Select an exact still mode and either a local probe or a saved inventory")
    if native_listing is not None and (
        native_selection is None or sha256(native_listing).hexdigest() != native_selection["listing_sha256"]
    ):
        raise ValueError("The retained native inventory does not match the selected listing digest")
    if native_selection is not None:
        if native_selection["sensor"].casefold() != provenance["sensor"].casefold():
            raise ValueError("The selected native inventory sensor does not match the source information")
    directory = Path(directory).resolve()
    directory.mkdir(mode=0o700, exist_ok=False)
    sync_path(directory.parent)
    report = {
        "schema": "wanda.pi-first-light-run/v1", "node_id": node_id, "session_id": session_id,
        "source": provenance, "field_of_view": field_of_view, "tracking_enabled": False,
        "opened_sensor_model": None, "opened_camera_id": None, "run_started_at_utc": utc_now(),
        "requested_exposure_us": exposure_us, **gain_settings,
        "frames": [], "session": None, "issues": [],
    }
    if focus_dioptres is not None:
        report["requested_lens_position_dioptres"] = focus_dioptres
    with hold_run(directory, new=True):
        if probe_native:
            inventory = capture_inventory()
            report["native_inventory"] = retain_native_inventory(directory, inventory.stdout, inventory)
            if inventory.outcome != "exited" or inventory.exit_code != 0:
                report["issues"].append(f"Native camera enumeration failed ({inventory.outcome}, exit {inventory.exit_code})")
                return finalize(directory, report)
            try:
                native_selection = select_camera(inventory.stdout, camera_id, still_mode)
                if native_selection["sensor"].casefold() != provenance["sensor"].casefold():
                    raise ValueError("The selected native inventory sensor does not match the source information")
            except ValueError as error:
                report["issues"].append(str(error))
                return finalize(directory, report)
        elif native_listing is not None:
            report["native_inventory"] = retain_native_inventory(directory, native_listing)
        if native_selection is not None:
            report["native_camera_selection"] = {key: native_selection[key] for key in NATIVE_SELECTION_FIELDS}
            camera_factory = partial(camera_factory, camera_id=native_selection["camera_id"],
                                     still_mode=tuple(native_selection["selected_still_mode"]))
        source = local_source(directory, source, copy_coverage=True)
        if max_clock_shift_ms is not None:
            report["clock_check"] = {
                "method": "timedatectl-ntp-and-boottime", "max_shift_ns": max_clock_shift_ms * 1_000_000,
                "before": sample_clock(before_capture=True), "after": None, "offset_change_ns": None,
            }
        record_session(directory, session_id, provenance["sensor"], exposure_us, gain, report, camera_factory, source)
        if "clock_check" in report:
            report["clock_check"]["after"] = sample_clock(before_capture=False)
        verify_frames(directory, node_id=node_id, session_id=session_id, source=source, exposure_us=exposure_us, report=report)
        return finalize(directory, report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="New local output directory, or an existing run for --recover")
    parser.add_argument("--recover", action="store_true", help="Verify surviving captures from a closed run without opening the camera")
    parser.add_argument("--source-info", type=Path)
    parser.add_argument("--node-id")
    parser.add_argument("--session-id")
    parser.add_argument("--exposure-us", type=int)
    parser.add_argument("--gain", type=float)
    parser.add_argument("--gain-tolerance", type=float, help="Maximum absolute analogue gain error (default 1%% of --gain)")
    parser.add_argument("--focus-dioptres", type=float, help="Lock a supported lens at a locally selected position")
    parser.add_argument("--max-clock-shift-ms", type=int,
                        help="Check local synchronization and bound the change in UTC offset during capture")
    native = parser.add_mutually_exclusive_group()
    native.add_argument("--rpicam-listing", type=Path, help="Bind the run to the saved native camera inventory")
    native.add_argument("--probe-native", action="store_true", help="Retain a fresh local rpicam-still list-cameras check before opening the sensor")
    parser.add_argument("--camera-id", help="Exact libcamera ID for either native inventory option")
    parser.add_argument("--still-mode", help="WIDTH:HEIGHT:BIT_DEPTH for either native inventory option")
    args = parser.parse_args()
    new_capture_args = (args.source_info, args.node_id, args.exposure_us, args.gain)
    if args.recover:
        if args.probe_native or any(value is not None for value in (
            *new_capture_args, args.session_id, args.rpicam_listing, args.camera_id, args.still_mode, args.max_clock_shift_ms,
            args.gain_tolerance,
            args.focus_dioptres,
        )):
            parser.error("Recovery uses the run's retained settings")
        try:
            report = recover_first_light(args.directory)
        except (OSError, ValueError, TypeError, KeyError, OverflowError, AttributeError) as error:
            parser.exit(1, f"{error}\n")
        print(args.directory.resolve() / REPORT_NAME)
        return 0 if report["session_verified"] else 2
    if any(value is None for value in new_capture_args):
        parser.error("A new run requires --source-info, --node-id, --exposure-us and --gain")
    if not (args.probe_native or args.rpicam_listing is not None) and (args.camera_id is not None or args.still_mode is not None):
        parser.error("--camera-id and --still-mode select a camera from a native inventory")
    try:
        source = load_object(args.source_info.read_bytes(), "Source information")
        selection = raw = mode = camera_id = None
        if args.probe_native or args.rpicam_listing is not None:
            mode_text = args.still_mode if args.still_mode is not None else os.environ.get("WANDA_PI_STILL_MODE")
            mode = parse_still_mode(mode_text)
            if mode is None:
                raise ValueError("Select --still-mode or WANDA_PI_STILL_MODE when using a native inventory")
            camera_id = args.camera_id if args.camera_id is not None else os.environ.get("WANDA_PI_CAMERA_ID")
            if args.rpicam_listing is not None:
                raw = read_archive_file(args.rpicam_listing.resolve(strict=True), MAX_LISTING_BYTES)
                selection = select_camera(raw, camera_id, mode)
        report = run_first_light(args.directory, source=source, node_id=args.node_id, session_id=args.session_id or "first-light",
                                exposure_us=args.exposure_us, gain=args.gain, native_selection=selection, native_listing=raw,
                                probe_native=args.probe_native, camera_id=camera_id, still_mode=mode,
                                max_clock_shift_ms=args.max_clock_shift_ms, gain_tolerance=args.gain_tolerance,
                                focus_dioptres=args.focus_dioptres)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(args.directory.resolve() / REPORT_NAME)
    return 0 if report["session_verified"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
