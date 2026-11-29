"""Record a private dark control paired to one verified WANDA light frame."""

import argparse
from datetime import datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re

from PIL import Image

from camera.pi_still import PiStillProfile
from dev_tools.check_pi_first_light import jpeg_diagnostics
from dev_tools.export_pi_observation import (
    load_object, optics_profile, read_verified_pi_still, select_times, verify_pi_observation_still,
)
from dev_tools.run_pi_first_light import REPORT_NAME as LIGHT_REPORT, assess_analogue_gain, assess_fixed_focus, open_pi_camera
from utils.observation import OBSERVATION_ID, SHA256_HEX, manifest_bytes
from utils.observation_files import load_archive, read_archive_file


DARK_REPORT = "dark-reference.json"
MAX_REPORT_BYTES = 64 * 1024
FRAME_BUNDLE = re.compile(r"observations/(image_[0-9]{4})")


def read_verified_light(run, capture_id, *, report_sha256=None):
    run = Path(run).resolve(strict=True)
    raw = read_archive_file(run / LIGHT_REPORT, MAX_REPORT_BYTES)
    digest = sha256(raw).hexdigest()
    if report_sha256 is not None and digest != report_sha256:
        raise ValueError("The first-light report does not match the selected SHA-256")
    report = load_object(raw, "WANDA first-light report")
    session, node = report["session_id"], report["node_id"]
    camera_id, sensor = report["opened_camera_id"], report["opened_sensor_model"]
    if (
        report["schema"] != "wanda.pi-first-light-run/v1" or report["tracking_enabled"] is not False
        or not all(isinstance(key, str) and OBSERVATION_ID.fullmatch(key) for key in (session, node, capture_id))
        or not isinstance(camera_id, str) or not camera_id.strip() or not isinstance(sensor, str) or not sensor.strip()
    ):
        raise ValueError("Select a fixed first-light session with the opened Pi identified")
    matches = [frame for frame in report["frames"] if frame["capture_id"] == capture_id]
    if len(matches) != 1 or matches[0]["exposure_within_tolerance"] is not True:
        raise ValueError("Select one completed light frame verified at the chosen exposure")
    frame = matches[0]
    name = FRAME_BUNDLE.fullmatch(frame["bundle"])
    revision = frame["manifest_sha256"]
    if name is None or not SHA256_HEX.fullmatch(revision):
        raise ValueError("The selected light needs its original session still and pinned observation bundle")
    _, light, archived = load_archive(run / frame["bundle"], node, revision)
    original = run / session / (name[1] + ".jpg")
    if (
        light["capture_id"] != capture_id or light["session_id"] != session
        or light["provenance"].get("sensor", "").casefold() != sensor.casefold()
    ):
        raise ValueError("The light archive does not match the selected session, capture or sensor")
    focus_dioptres = report.get("requested_lens_position_dioptres")
    verify_pi_observation_still(original, light, archived, focus_dioptres=focus_dioptres)
    profile = optics_profile(light)
    if profile is None or profile["pi_imaging"]["sensor_model"].casefold() != sensor.casefold():
        raise ValueError("The selected light needs complete same-frame sensor mode, crop and transform")
    result = {
        "first_light_report_sha256": digest, "session_verified": report["session_verified"],
        "node_id": node, "capture_id": capture_id, "manifest_sha256": revision,
        "image_sha256": light["image"]["sha256"], "completed_at_utc": light["completed_at_utc"],
        "camera_id": camera_id, "sensor": sensor, "optics": profile,
        "exposure_us": light["exposure_us"], "analogue_gain": light["analogue_gain"],
    }
    if "clock_check" in report:
        result["first_light_clock_state"] = report["clock_check"]["state"]
    if "analogue_gain_tolerance" in report:
        result["first_light_gain_within_tolerance"] = assess_analogue_gain(report, light["analogue_gain"])
    if "requested_lens_position_dioptres" in report:
        result["first_light_focus_verified"] = assess_fixed_focus(report, light.get("lens_position_dioptres"))
        result["requested_lens_position_dioptres"] = focus_dioptres
    return result, light, archived


def select_light(run, capture_id, *, report_sha256=None, inspect_jpeg=False, region=None):
    result, _, archived = read_verified_light(run, capture_id, report_sha256=report_sha256)
    if inspect_jpeg:
        with Image.open(BytesIO(archived), formats=["JPEG"]) as decoded:
            result["jpeg_diagnostics"] = jpeg_diagnostics(decoded, region)
    return result


def capture_dark(jpeg, light, profile, camera_factory):
    optics = light["optics"]["pi_imaging"]
    mode = (*optics["sensor_output_size_px"], optics["sensor_bit_depth"])
    camera = camera_factory(jpeg.parent, camera_id=light["camera_id"], still_mode=mode)
    try:
        camera.initialize()
        if (
            camera.opened_camera_id != light["camera_id"]
            or not camera.sensor_model or camera.sensor_model.casefold() != light["sensor"].casefold()
        ):
            raise ValueError("The dark control must use the light frame's opened Pi camera")
        if not camera.capture_file_once(jpeg, still_profile=profile):
            raise OSError("The Pi did not save the dark control")
    finally:
        camera.cleanup()


def compare_dark(jpeg, light, profile, report, *, region=None):
    evidence, record, image, contents = read_verified_pi_still(jpeg)
    started, completed = select_times(record)
    report["dark"] = {
        "file": jpeg.name, "evidence_sha256": sha256(evidence).hexdigest(), "image": image,
        "started_at_utc": started, "completed_at_utc": completed,
        "exposure_us": record.get("exposure_us"), "analogue_gain": record.get("analogue_gain"),
        "pi_imaging": record.get("pi_imaging"),
    }
    if (
        record.get("requested") != profile.requested_controls()
        or not profile.matches(record.get("exposure_us"), record.get("analogue_gain"))
    ):
        report["issues"].append("The dark exposure and gain did not match the selected light profile")
    optics = light["optics"]
    if record.get("pi_imaging") != optics["pi_imaging"] or [image["width_px"], image["height_px"]] != optics["image_size_px"]:
        report["issues"].append("The dark sensor mode, crop, transform or JPEG dimensions differ from the light")
    if datetime.fromisoformat(completed) < datetime.fromisoformat(light["completed_at_utc"]):
        report["issues"].append("The dark receipt precedes the selected light frame")
    if not report["issues"]:
        with Image.open(BytesIO(contents), formats=["JPEG"]) as decoded:
            dark_pixels = jpeg_diagnostics(decoded, region)
        light_pixels = light["jpeg_diagnostics"]
        report["dark"]["jpeg_diagnostics"] = dark_pixels
        report["jpeg_comparison"] = {
            "identical_decoded_rgb": light_pixels["decoded_rgb_sha256"] == dark_pixels["decoded_rgb_sha256"],
            "light_minus_dark_median_luminance_code": (
                light_pixels["luminance_quantiles_code"]["p50"] - dark_pixels["luminance_quantiles_code"]["p50"]
            ),
        }


def record_dark(run, output, *, capture_id, cover, exposure_tolerance_us=0, gain_tolerance=0,
                region=None, camera_factory=open_pi_camera):
    if not isinstance(cover, str) or not cover.strip():
        raise ValueError("Describe the opaque cover used to block light at capture")
    light = select_light(run, capture_id, inspect_jpeg=True, region=region)
    profile = PiStillProfile(light["exposure_us"], light["analogue_gain"], exposure_tolerance_us, gain_tolerance)
    output = Path(output).resolve()
    output.mkdir(mode=0o700, exist_ok=False)
    report = {
        "schema": "wanda.pi-dark-reference/v1", "light": light, "operator_cover": cover.strip(),
        "requested_controls": profile.requested_controls(), "dark": None, "issues": [],
    }
    jpeg = output / "dark.jpg"
    try:
        capture_dark(jpeg, light, profile, camera_factory)
    except KeyboardInterrupt:
        report["issues"].append("Dark capture interrupted by the operator")
    except Exception as error:
        report["issues"].append(str(error))
    if jpeg.exists() or not report["issues"]:
        try:
            compare_dark(jpeg, light, profile, report, region=region)
        except (OSError, ValueError, TypeError, KeyError, OverflowError, Image.DecompressionBombError) as error:
            report["issues"].append(str(error))
    report["matched"] = report["dark"] is not None and not report["issues"]
    staged = output / f".{DARK_REPORT}.tmp"
    staged.write_bytes(manifest_bytes(report))
    staged.replace(output / DARK_REPORT)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path, help="Existing WANDA first-light run directory")
    parser.add_argument("output", type=Path, help="New private directory for the dark control")
    parser.add_argument("--capture-id", required=True, help="Exact ID of the selected light frame")
    parser.add_argument("--cover", required=True, help="Operator description of the opaque cover in place")
    parser.add_argument("--exposure-tolerance-us", type=int, default=0)
    parser.add_argument("--gain-tolerance", type=float, default=0)
    parser.add_argument("--region", type=int, nargs=4, metavar=("X", "Y", "WIDTH", "HEIGHT"),
                        help="Compare luminance in the same stored-pixel rectangle on both JPEGs")
    args = parser.parse_args()
    try:
        report = record_dark(args.run, args.output, capture_id=args.capture_id, cover=args.cover,
                             exposure_tolerance_us=args.exposure_tolerance_us, gain_tolerance=args.gain_tolerance,
                             region=args.region)
    except (OSError, ValueError, TypeError, KeyError, OverflowError, Image.DecompressionBombError) as error:
        parser.exit(1, f"{error}\n")
    print(args.output.resolve() / DARK_REPORT)
    return 0 if report["matched"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
