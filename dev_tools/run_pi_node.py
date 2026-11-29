"""Check or start a fixed Raspberry Pi observatory with its OS camera stack."""

import argparse
import json
import os
from pathlib import Path
import sys

from dev_tools.check_pi_runtime import report_runtime


def check_selection(configuration, environment, report):
    from camera.pi_still import parse_still_mode
    from dev_tools.check_pi_camera import capture_inventory, probe_configuration, select_camera
    from utils.observation_files import load_archive
    from web.observatory_node import check_startup_still_mode, select_node_archive, validate_capture_binding

    if environment.get("MOCK_CAMERA") == "1" or "WANDA_CAMERA_INDEX" in environment:
        raise ValueError("Use the selected CSI camera for the fixed Pi node")
    settings, bundle, _ = select_node_archive(configuration)
    node, revision = settings["node_id"], settings["revision"]
    _, observation, _ = load_archive(bundle, node, revision)
    report["node_id"] = node
    report["archive_revision"] = revision
    camera_id = environment.get("WANDA_PI_CAMERA_ID")
    mode = parse_still_mode(environment.get("WANDA_PI_STILL_MODE"))
    profile, focus_dioptres = None, None
    if settings["capturers"]:
        profile, light = validate_capture_binding(settings, observation)
        if light is not None:
            focus_dioptres = light.get("requested_lens_position_dioptres")
            imaging = light["optics"]["pi_imaging"]
            selected_mode = (*imaging["sensor_output_size_px"], imaging["sensor_bit_depth"])
            if (camera_id is not None and camera_id != light["camera_id"]) or (mode is not None and mode != selected_mode):
                raise ValueError("The selected CSI device and still mode must match the pinned first-light run")
            camera_id, mode = light["camera_id"], selected_mode
            environment["WANDA_PI_STILL_MODE"] = ":".join(map(str, mode))
        check_startup_still_mode(observation, mode)
    inventory = capture_inventory()
    native = {"outcome": inventory.outcome, "exit_code": inventory.exit_code}
    report["native_inventory"] = native
    try:
        if inventory.outcome != "exited" or inventory.exit_code != 0:
            raise ValueError("Native CSI camera enumeration did not complete successfully")
        selected = select_camera(inventory.stdout, camera_id, mode)
    except ValueError:
        # rpicam-still may exit successfully when there are no cameras.
        native.update(stdout=inventory.stdout.decode(errors="replace"), stderr=inventory.stderr.decode(errors="replace"))
        detail = inventory.launch_error or native["stderr"].strip()
        if detail:
            native["diagnostic"] = detail
        raise
    report["camera"] = {key: selected[key] for key in ("camera_id", "sensor", "listing_sha256")}
    if mode is not None:
        report["camera"]["still_mode"] = list(mode)
    provenance = observation["provenance"]
    if provenance["kind"] == "physical" and selected["sensor"].casefold() != provenance.get("sensor", "").casefold():
        raise ValueError("The selected CSI sensor does not match the pinned startup observation")
    if profile is not None and mode is not None:
        configured = probe_configuration(selected, still_profile=profile, focus_dioptres=focus_dioptres)
        report["wanda_configuration"] = configured
        if not configured["manual_profile"]["applicable"]:
            raise ValueError("The configured Pi still mode cannot apply the protected exposure and gain profile")
        if focus_dioptres is not None and not configured["manual_focus"]["applicable"]:
            raise ValueError("The configured Pi still mode cannot apply the protected focus position")
    return selected["camera_id"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("configuration", type=Path, help="Private observatory node configuration")
    parser.add_argument("--check", action="store_true", help="Run the preflight without starting a camera stream or server")
    parser.add_argument("--port", type=int, default=os.environ.get("WANDA_PORT", "5055"), help="Backend loopback port")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("Select a valid loopback port")

    runtime = report_runtime(include_node=True)
    report = {"schema": "wanda.pi-node-startup/v1", "runtime": runtime,
              "listen": {"host": "127.0.0.1", "port": args.port}}
    environment = os.environ.copy()
    try:
        if not runtime["system_imports_pass"] or not runtime["rpicam_still"]:
            raise ValueError("Install the selected OS dependencies and run with the system Python")
        configuration = args.configuration.resolve(strict=True)
        camera_id = check_selection(configuration, environment, report)
    except (OSError, ValueError, RuntimeError, ImportError, KeyError, TypeError, AttributeError, OverflowError) as error:
        report.update(preflight_pass=False, error=str(error))
        print(json.dumps(report, indent=2))
        return 2

    report["preflight_pass"] = True
    print(json.dumps(report, indent=2), flush=True)
    if args.check:
        return 0
    environment.update(WANDA_LOCAL="1", MOCK_MOUNT="1", WANDA_PORT=str(args.port),
                       WANDA_OBSERVATORY_CONFIG=str(configuration), WANDA_PI_CAMERA_ID=camera_id)
    os.chdir(Path(__file__).resolve().parents[1])
    os.execve(sys.executable, [sys.executable, "-Es", "main.py"], environment)


if __name__ == "__main__":
    raise SystemExit(main())
