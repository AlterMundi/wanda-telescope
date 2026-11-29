"""Cross-check the selected CSI camera and mode before a WANDA first-light run."""

import argparse
from dataclasses import dataclass
from hashlib import sha256
from math import isfinite
import os
from pathlib import Path
import re
from selectors import EVENT_READ, DefaultSelector
from shutil import which
from subprocess import DEVNULL, PIPE, Popen, TimeoutExpired
from tempfile import TemporaryDirectory
from time import monotonic

from camera.pi_still import PiStillProfile, configured_still_mode, control_range, parse_still_mode
from utils.observation import manifest_bytes
from utils.observation_files import read_archive_file


CAMERA_ROW = re.compile(r"\s*(\d+)\s*:\s*([^\[\n]+?)\s*\[[^\]]*\]\s*\(([^\n]+)\)\s*")
FORMAT_ROW = re.compile(r"\s*(?:Modes:\s*)?'([\w-]+)'\s*:\s*(.*)")
RAW_DEPTH = re.compile(r"(?:S(?:RGGB|GRBG|GBRG|BGGR)|R)([1-9][0-9]?)(?:_(CSI2P|PISP_COMP[12]))?")
MODE_ROW = re.compile(
    r"\s*([1-9]\d*)x([1-9]\d*)\s*\[(\d+(?:\.\d+)?|nan) fps\s*-\s*"
    r"\((-?\d+),\s*(-?\d+)\)/([1-9]\d*)x([1-9]\d*) crop\]\s*",
)
MAX_LISTING_BYTES = 256 * 1024
NATIVE_ARGS = ("--list-cameras",)
FOCUS_CONTROLS = ("AfMode", "AfTrigger", "LensPosition")


@dataclass(frozen=True)
class NativeInventory:
    executable: str | None
    stdout: bytes
    stderr: bytes
    outcome: str
    exit_code: int | None
    launch_error: str | None = None


def capture_inventory(*, timeout_s=15):
    """Collect the native camera inventory with bounded time and combined output."""
    if not isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError("Select a positive finite inventory deadline")
    executable = which("rpicam-still")
    if executable is None:
        return NativeInventory(None, b"", b"", "unavailable", None, "rpicam-still is unavailable")
    buffers = {"stdout": bytearray(), "stderr": bytearray()}
    remaining_bytes = MAX_LISTING_BYTES
    deadline = monotonic() + timeout_s
    outcome = "exited"
    try:
        process = Popen([executable, *NATIVE_ARGS], stdin=DEVNULL, stdout=PIPE, stderr=PIPE)
    except OSError as error:
        return NativeInventory(executable, b"", b"", "unavailable", None, str(error))
    with process, DefaultSelector() as selector:
        try:
            for stream in buffers:
                selector.register(getattr(process, stream), EVENT_READ, stream)
            while selector.get_map() and outcome == "exited":
                remaining = deadline - monotonic()
                events = selector.select(remaining) if remaining > 0 else []
                if not events:
                    outcome = "timeout"
                    break
                for key, _ in events:
                    chunk = os.read(key.fd, min(8192, remaining_bytes + 1))
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    buffers[key.data].extend(chunk[:remaining_bytes])
                    remaining_bytes -= len(chunk)
                    if remaining_bytes < 0:
                        outcome = "output_limit"
                        break
            if outcome == "exited":
                try:
                    process.wait(timeout=max(0, deadline - monotonic()))
                except TimeoutExpired:
                    outcome = "timeout"
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
    return NativeInventory(executable, bytes(buffers["stdout"]), bytes(buffers["stderr"]), outcome, process.returncode)


def parse_listing(raw):
    cameras, camera, pixel_format = [], None, None
    lines = raw.decode("utf-8").splitlines()
    first = next((index for index, line in enumerate(lines) if line.strip() == "Available cameras"), None)
    if first is None:
        raise ValueError("No native camera inventory found in rpicam-still --list-cameras output")
    for line in lines[first + 1:]:
        item = CAMERA_ROW.fullmatch(line)
        if item is not None:
            index, model, identifier = item.groups()
            camera = {"rpicam_index": int(index), "sensor": model.strip(), "camera_id": identifier, "modes": []}
            cameras.append(camera)
            pixel_format = None
            continue
        if camera is None:
            continue
        format_row = FORMAT_ROW.fullmatch(line)
        if format_row:
            pixel_format, line = format_row.groups()
        mode = MODE_ROW.fullmatch(line)
        if mode and pixel_format is not None:
            width, height, fps, *crop = mode.groups()
            depth = RAW_DEPTH.fullmatch(pixel_format)
            bit_depth = None
            if depth is not None:
                bit_depth = 16 if depth[2] in ("PISP_COMP1", "PISP_COMP2") else int(depth[1])
            camera["modes"].append({
                "size_px": [int(width), int(height)], "bit_depth": bit_depth,
                "format": pixel_format, "max_fps": None if fps == "nan" else float(fps),
                "native_reported_crop_px": list(map(int, crop)),
            })
    if not cameras:
        raise ValueError("No CSI camera rows found in the native inventory")
    if any(len({camera[key] for camera in cameras}) != len(cameras) for key in ("rpicam_index", "camera_id")):
        raise ValueError("The native inventory contains duplicate camera indices or IDs")
    return cameras


def select_camera(raw, camera_id=None, still_mode=None):
    cameras = parse_listing(raw)
    matches = [camera for camera in cameras if camera_id is None or camera_id == camera["camera_id"]]
    if len(matches) != 1:
        raise ValueError("Select one exact libcamera ID from the native inventory")
    camera = matches[0]
    report = {"listing_sha256": sha256(raw).hexdigest(), **camera}
    if still_mode is not None:
        width, height, depth = still_mode
        modes = [mode for mode in camera["modes"] if (mode["size_px"], mode["bit_depth"]) == ([width, height], depth)]
        if not modes:
            raise ValueError("The exact still size and bit depth are absent from this camera's native listing")
        if any(
            (mode["native_reported_crop_px"], mode["max_fps"]) != (modes[0]["native_reported_crop_px"], modes[0]["max_fps"])
            for mode in modes[1:]
        ):
            raise ValueError("The native listing has different crops or rates at the selected size and depth")
        report["selected_still_mode"] = list(still_mode)
    return report


def probe_configuration(selection, *, camera_type=None, still_profile=None, focus_dioptres=None):
    """Configure with the same WANDA driver as capture, then release it without starting the stream."""
    if camera_type is None:
        from camera.implementations.pi_camera import PiCamera
        camera_type = PiCamera
    mode = tuple(selection["selected_still_mode"])
    with TemporaryDirectory(prefix="wanda-pi-camera-check-") as folder:
        backend = camera_type(capture_dir=folder, camera_id=selection["camera_id"], still_mode=mode)
        try:
            try:
                if still_profile is not None:
                    # Leave shutter and gain unset while configuring the closed stream.
                    backend.exposure_mode = "auto"
                backend.initialize()
                if still_profile is not None:
                    backend.configure(backend.create_still_configuration(), strict_controls=True)
            except Exception as error:
                raise RuntimeError(f"WANDA could not configure the selected camera: {error}") from error
            model = backend.sensor_model
            negotiated = configured_still_mode(backend.camera.camera_configuration())
            if (
                backend.opened_camera_id != selection["camera_id"] or not model
                or model.casefold() != selection["sensor"].casefold() or negotiated != mode
            ):
                raise ValueError("WANDA opened a sensor or configured a still mode different from the native selection")
            controls = backend.camera.camera_controls
            report = {
                "opened_camera_id": backend.opened_camera_id, "sensor": model,
                "negotiated_still_mode": list(negotiated),
                "reported_control_ranges": {
                    name: control_range(controls.get(name)) for name in ("ExposureTime", "AnalogueGain", "FrameDurationLimits")
                },
                "reported_focus_controls": [name for name in FOCUS_CONTROLS if name in controls],
                "reported_lens_position_range": control_range(controls.get("LensPosition"), allow_signed=True),
            }
            if still_profile is not None:
                report["manual_profile"] = {
                    "requested": still_profile.requested_controls(),
                    **backend.plan_still_controls(still_profile),
                }
            if focus_dioptres is not None:
                report["manual_focus"] = {
                    "requested_lens_position_dioptres": focus_dioptres,
                    "applicable": backend.supports_fixed_focus(focus_dioptres),
                }
            return report
        finally:
            backend.cleanup()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("listing", nargs="?", type=Path, help="Saved stdout from rpicam-still --list-cameras")
    source.add_argument("--live", action="store_true", help="Read and retain the native inventory and diagnostics now")
    parser.add_argument("--camera-id", default=os.environ.get("WANDA_PI_CAMERA_ID"))
    parser.add_argument("--still-mode", default=os.environ.get("WANDA_PI_STILL_MODE"))
    parser.add_argument("--configure", action="store_true", help="Configure the selected WANDA camera and close it without capturing")
    parser.add_argument("--exposure-us", type=int, help="Check an exact manual exposure in microseconds with --gain and --configure")
    parser.add_argument("--gain", type=float, help="Check an exact analogue gain with --exposure-us and --configure")
    args = parser.parse_args()
    report = {"schema": "wanda.pi-camera-check/v1"}
    exit_code = 0
    try:
        mode = parse_still_mode(args.still_mode)
        if args.configure and mode is None:
            raise ValueError("Select the exact still mode before configuring the camera")
        profile = None
        if args.exposure_us is not None or args.gain is not None:
            if not args.configure or args.exposure_us is None or args.gain is None:
                raise ValueError("Use --exposure-us and --gain together with --configure")
            profile = PiStillProfile(args.exposure_us, args.gain, exposure_tolerance_us=0, analogue_gain_tolerance=0)
        if args.live:
            inventory = capture_inventory()
            raw = inventory.stdout
            report["native_inventory"] = {
                "executable": inventory.executable, "outcome": inventory.outcome, "exit_code": inventory.exit_code,
                "stdout": raw.decode(errors="replace"), "stderr": inventory.stderr.decode(errors="replace"),
                "stdout_sha256": sha256(raw).hexdigest(), "stderr_sha256": sha256(inventory.stderr).hexdigest(),
            }
            if inventory.launch_error is not None:
                report["native_inventory"]["launch_error"] = inventory.launch_error
            if inventory.outcome != "exited" or inventory.exit_code != 0:
                summary = f"Native camera enumeration failed ({inventory.outcome}, exit {inventory.exit_code})"
                raise ValueError(inventory.launch_error or summary)
        else:
            raw = read_archive_file(args.listing.resolve(strict=True), MAX_LISTING_BYTES)
        selection = select_camera(raw, args.camera_id, mode)
        report["native"] = selection
        if args.configure:
            configuration = probe_configuration(selection, still_profile=profile)
            report["wanda_configuration"] = configuration
            if profile is not None and not configuration["manual_profile"]["applicable"]:
                report["error"] = "The selected still mode cannot apply the exact requested exposure and gain"
                exit_code = 2
    except (OSError, ValueError, RuntimeError, ImportError, KeyError) as error:
        if not args.live:
            parser.exit(1, f"{error}\n")
        report["error"] = str(error)
        exit_code = 2
    print(manifest_bytes(report).decode(), end="")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
