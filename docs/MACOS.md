# Run WANDA locally on macOS

Use a camera that macOS exposes as a video input, such as a USB UVC webcam or an HDMI-to-UVC capture adapter. A Raspberry Pi CSI ribbon camera still needs a Raspberry Pi. Astronomy cameras that require a vendor SDK need their own adapter unless they provide a macOS video input.

Install [Python 3.13](https://www.python.org/downloads/macos/) and check that `python3` is on your Terminal path. Python 3.12–3.14 is supported. macOS 14 or newer is the baseline for the checked NumPy wheels.

Open Terminal on the Mac, move to the folder where you want the project, and clone the review branch:

```bash
git clone --branch feat/macos-local-camera https://github.com/AlterMundi/wanda-telescope.git
cd wanda-telescope
```

For an existing checkout, fetch and switch to the review branch:

```bash
git fetch origin feat/macos-local-camera:refs/remotes/origin/feat/macos-local-camera
git switch feat/macos-local-camera
git pull --ff-only origin feat/macos-local-camera
```

Connect the camera and launch WANDA:

```bash
./scripts/run-local.sh 0
```

The first run installs dependencies into `.venv` and `wanda-telescope/node_modules` and builds the frontend. The launcher uses your installed Node.js if it meets the version requirement and includes npm. Otherwise it downloads a checksum-verified Node.js 24 LTS from nodejs.org into `.wanda-tools` in the checkout. This requires no administrator rights and applies only to WANDA.

WANDA opens [http://127.0.0.1:3000](http://127.0.0.1:3000) once it has a camera and the two processes have started. Press **Ctrl+C** in the same Terminal to stop them. The launcher uses loopback ports 3000 and 5055.

1. If macOS asks for camera access, allow it for the Terminal or Python launcher. Run the same command again if the first attempt ended while the permission prompt was open. Check **System Settings → Privacy & Security → Camera** if access was denied.
2. Move something in front of the external lens and verify that the **Camera Feed** changes. If you see the built-in camera, stop WANDA and try `./scripts/run-local.sh 1`. AVFoundation assigns device indices for the set of connected devices. Use `system_profiler SPCameraDataType` to check whether macOS sees the device. If the device is busy, close the other camera application and restart WANDA.
3. Click **Capture Image** and open the newest JPEG under **Recent Captures**. Files are written to `~/Pictures/WANDA`. Set `WANDA_CAPTURE_DIR` before launching to choose a different directory.

On macOS, this USB route uses the camera's automatic exposure and saves JPEGs at the active video resolution. It can use WANDA's live preview, single still capture, and capture sessions. The mount runs in simulation. A Raspberry Pi camera can supply the sensor controls and RAW capabilities exposed by its own backend.

Use `./scripts/run-local.sh --mock` for a synthetic feed and a separate capture directory. Use `./scripts/run-local.sh --setup` to rebuild after switching revisions. A camera index that fails to open exits with an error so it cannot silently show simulated footage.

Apple documents [camera permissions on macOS](https://support.apple.com/guide/mac-help/control-access-to-your-camera-mchlf6d108da/mac). The [OpenCV AVFoundation implementation](https://github.com/opencv/opencv/blob/4.x/modules/videoio/src/cap_avfoundation_mac.mm) defines device ordering and supported controls.
