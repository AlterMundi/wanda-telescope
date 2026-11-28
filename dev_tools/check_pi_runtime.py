"""Report whether WANDA can use the Raspberry Pi OS system package stack."""

import argparse
from importlib import import_module
import json
from pathlib import Path
import platform
import shutil
import sys


SYSTEM_PACKAGES = Path("/usr/lib/python3/dist-packages")
CAMERA_MODULES = ("libcamera", "picamera2", "numpy", "cv2", "PIL")
NODE_MODULES = ("flask", "flask_cors", "flask_socketio", "simple_websocket")


def report_runtime(include_node):
    imports = {}
    modules = CAMERA_MODULES + NODE_MODULES if include_node else CAMERA_MODULES
    for name in modules:
        try:
            module = import_module(name)
            origin = Path(module.__file__).resolve(strict=True)
        except (ImportError, OSError, RuntimeError, TypeError, ValueError) as error:
            imports[name] = {"origin": None, "system_package": False, "error": str(error)}
        else:
            imports[name] = {"origin": str(origin), "system_package": origin.is_relative_to(SYSTEM_PACKAGES)}

    return {
        "schema": "wanda.pi-runtime/v1", "profile": "node" if include_node else "first-light",
        "python": sys.version.split()[0], "executable": sys.executable, "architecture": platform.machine(),
        "rpicam_still": shutil.which("rpicam-still"), "imports": imports,
        "system_imports_pass": all(item["system_package"] for item in imports.values()),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node", action="store_true", help="Include the loopback node's web dependencies")
    args = parser.parse_args()
    report = report_runtime(args.node)
    print(json.dumps(report, indent=2))
    return 0 if report["system_imports_pass"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
