# Raspberry Pi first-light bench

Use the selected Pi and the actual CSI camera as the first fixed optical node.
The bench establishes the detected sensor, usable exposure range and image
coverage before selecting a permanent all-sky enclosure. Keep the mount motors
unpowered for this test.

## Use the system camera packages

On a selected Raspberry Pi OS Trixie bench, use the Raspberry Pi OS packages
for the camera bindings and their Python imaging dependencies. Install any
missing packages through the OS package manager, then check the exact system
interpreter that will run WANDA.
Use the archive keyring packaged with Raspberry Pi OS for package verification.
[Raspberry Pi OS archive keyring update](https://github.com/RPi-Distro/pi-gen/issues/862)

```sh
sudo apt install --no-install-recommends rpicam-apps-lite python3-picamera2 \
    python3-libcamera python3-numpy python3-opencv python3-pil
/usr/bin/python3 -Es -m dev_tools.check_pi_runtime
```

Run the import check from the WANDA checkout. It reports the actual module
origins and path to `rpicam-still`. The stock profile expects the imports from
`/usr/lib/python3/dist-packages`. Python's `-Es` flags ignore Python path
overrides and user-site packages. This check imports the bindings without
opening a device. Sensor detection and capture are the next bench steps.
[Raspberry Pi camera packages](https://www.raspberrypi.com/documentation/accessories/camera-software.html#picamera2)

## Identify the camera

With the Pi powered off, check that the CSI cable matches the Pi connector and
camera orientation before connecting it. Leave the current OS and boot
configuration in place for the initial check. On the Pi run:

```sh
rpicam-still --list-cameras
```

Record the Pi model, OS release, module/SKU or board revision if visible, detected
sensor and available modes. If the listing is empty or the command fails, keep
the exact output and check the ribbon, connector and documentation for the
actual module before selecting overlays or drivers. The historical
[UC-955 setup](ARDUCAM_UC955_SETUP.md) describes a particular Pivariety camera.
Select that setup only after identifying matching hardware.
[Raspberry Pi camera software reference](https://www.raspberrypi.com/documentation/accessories/camera-software.html#list-cameras)

An Arducam board marked `UC-517` is an IMX477 candidate. Arducam uses that
marking in its IMX477 board drawing. Use the module's full SKU to check the
host and ribbon before wiring. Arducam lists Raspberry Pi variants such as
B0240 with a CS mount, B0270 with a motorized IR-cut filter, and B0272 with
an M12 motorized-focus lens. Arducam support identifies B0369, which has also
shipped on a UC-517 board, as a DepthAI OAK variant. Use its product-specific
connection instructions if that SKU is present. Record the installed lens
from its markings or packaging. The sensor listing establishes what the Pi
detects. Measure sky coverage with the actual lens, sensor mode and housing.
[Arducam UC-517 board drawing](https://blog.arducam.com/camarray-arducam-12mp-imx477-synchronized-stereo-camera-bundle-kit/)
· [Arducam IMX477 product matrix](https://docs.arducam.com/Raspberry-Pi-Camera/High-Resolution/High-Resolution-Camera/#selection-guide)
· [Arducam B0369 platform clarification](https://forum.arducam.com/t/arducam-12mp-imx477-motorized-focus-camera-not-detected-on-raspberry-pi-3-and-4/13952)

When several devices are attached, record the exact `Id` from the Picamera2
inventory alongside its model and physical connector. The numeric order of
the enumeration can differ. Keep the same selected ID for the bench and
when starting the protected node.

```sh
/usr/bin/python3 -Es - <<'PY'
from picamera2 import Picamera2

for camera in Picamera2.global_camera_info():
    print(camera.get("Model"), camera["Id"])
PY
export WANDA_PI_CAMERA_ID='exact-libcamera-Id'
```

The Pi path checks the opened libcamera ID before configuring stills. Leave
the variable unset for the existing automatic selection.
[Picamera2 multiple-camera reference](https://datasheets.raspberrypi.com/camera/picamera2-manual.pdf)

### Match the native listing to WANDA's camera

From the WANDA checkout, collect the current inventory and diagnostics in
one private report. This first command enumerates cameras without making
an exposure.

```sh
(umask 077; /usr/bin/python3 -Es -m dev_tools.check_pi_camera --live > camera-check.json)
```

The report includes the native output and messages with their byte digests.
Exit 2 retains a diagnostic when the command is missing, no CSI camera is
listed, or selection or configuration fails. Preserve the first result
before changing any overlay or driver. If there are multiple devices, use
`--camera-id` with the exact libcamera ID from the listing.

For a saved listing, select the size and bit depth from the native mode
rows. The check reports the corresponding index for
`rpicam-still --camera`, the listing digest, and the selected camera's modes.
Picamera2 can enumerate the same devices in a different order.

```sh
rpicam-still --list-cameras > "$NATIVE_LISTING"
export WANDA_PI_CAMERA_ID='exact-libcamera-Id'
export WANDA_PI_STILL_MODE='WIDTH:HEIGHT:BIT_DEPTH'
/usr/bin/python3 -Es -m dev_tools.check_pi_camera "$NATIVE_LISTING" --configure
```

Run `--configure` on the selected Pi while other camera apps are stopped.
It opens the camera through WANDA, checks the driver-negotiated sensor mode,
reports available control ranges, and releases the camera without starting
the stream or making an exposure. Use `--live --configure` for a new listing
and the same check in one report. It includes the focus controls advertised
by the opened driver and the `LensPosition` range if present. Picamera2
normally expresses this range in dioptres, with zero for infinity. The command
can read an existing listing offline without `--configure`.
The camera identifier and raw inventory remain with the private bench record.
[Native camera and mode options](https://www.raspberrypi.com/documentation/accessories/camera-software.html#list-cameras)
· [Picamera2 sensor modes](https://datasheets.raspberrypi.com/camera/picamera2-manual.pdf)

To check a proposed manual shutter and gain, pass both values with
`--configure`. Use the exact ID and mode exported above.

```sh
/usr/bin/python3 -Es -m dev_tools.check_pi_camera --live --configure \
    --exposure-us 5000000 --gain 1.25
```

The report compares the requested values with the controls WANDA would send
for a still. It includes the configured frame-duration ceiling in microseconds
when available. An exact request outside those limits produces a report and
exit 2. The check leaves the stream stopped and does not send manual shutter
or gain controls. Measure the delivered shutter and gain from a completed frame.

## Confirm exposure with saved-frame metadata

Set up a stable temporary support with the optics in clear view. At night,
start with a short native still and repeat at longer exposures while retaining
the same camera, sensor mode, gain and lens. Run one camera application at a
time. The example uses camera index 0. Confirm the index against the listing.
For the pinned bench, use the index printed by the native listing check and
pass `--mode "$WANDA_PI_STILL_MODE"` to keep the same sensor mode.

```sh
(
    bench_dir=$(mktemp -d "${PWD}/wanda-first-light.XXXXXXXX") || exit 1
    printf '%s\n' "$bench_dir"
    for shutter_us in 100000 1000000 5000000 15000000 30000000
    do
        rpicam-still --camera 0 --nopreview --immediate \
            --shutter "$shutter_us" --gain 1 --awbgains 1,1 \
            --metadata-format json --metadata "$bench_dir/$shutter_us.json" \
            --output "$bench_dir/$shutter_us.jpg" || exit 1
    done
)
```

Compare requested shutter values with `ExposureTime` in the corresponding
JSON. Record `AnalogueGain`, image dimensions and mode crop as reported.
Treat a missing readback as unknown and repeat a clamped shutter to confirm
the limit in that configuration. The sequence is a starting ladder. If longer
times are needed, extend it only after the shorter frames decode and the
metadata follows the requested values.
[Raspberry Pi long-exposure guide](https://www.raspberrypi.com/documentation/accessories/camera-software.html#capture-long-exposures)

From the WANDA checkout with Pillow installed, summarize a finished or
interrupted ladder. Substitute the path printed by the capture shell or the
directory where its JPEG and JSON pairs were copied.

```sh
/usr/bin/python3 -Es -m dev_tools.check_pi_first_light /path/to/wanda-first-light
```

For a different ladder, add its requested exposures in microseconds in capture
order. The report includes both file hashes and the decoded JPEG dimensions.
It flags exposure differences beyond the larger of 1 ms or 1% of the request.
That comparison is a bench diagnostic. The command exits with status 1 if any
expected pair or exposure/gain readback is missing or invalid. A complete
report can still show a mismatch. Preserve the actual sensor mode and clock
source with the bench notes and keep the images and metadata local.

The report also includes the encoded JPEG luminance percentiles, fractions
at code values 0 and 255, and any exposure groups that decoded to identical
RGB pixels. Use `--region X Y WIDTH HEIGHT` with zero-based stored-pixel
coordinates for a clear sky patch inside the lens footprint. The duplicate
check covers the full stored image. Review flat or repeated images alongside
the exposure readbacks before selecting a night frame.

Run the WANDA two-frame session with tracking off. Choose one verified
light frame for the private [matched dark control](#record-a-matched-dark-control).

WANDA uses Picamera2's native still size and limits for the configured mode.
The IMX477 scientific tuning is tried only when Picamera2 identifies that
sensor. Other sensors use their system tuning. The preview's frame-duration
ceiling can shorten preview exposures while the requested still shutter and
gain stay selected. WANDA applies the current still-mode limits before
starting a capture. The saved-frame exposure and gain establish what the
sensor actually delivered.
[Picamera2 controls and use cases](https://datasheets.raspberrypi.com/camera/picamera2-manual.pdf)

If the bench verified a particular mode, set `WANDA_PI_STILL_MODE` to its
advertised `WIDTH:HEIGHT:BIT_DEPTH`. Use the size and depth from the selected
camera's mode listing. This setting applies to WANDA stills and their optional
RAW frames. The camera can use its normal preview configuration between stills.

```sh
export WANDA_PI_STILL_MODE='WIDTH:HEIGHT:BIT_DEPTH'
```

WANDA checks the advertised modes, then checks both the negotiated
configuration and the completed request before saving the still. If the
same dimensions and depth describe different crops or frame rates in the
inventory, choose an unambiguous mode or resolve the distinction on the
camera before collecting the calibration frame. With the variable unset,
WANDA keeps the automatic still-mode behavior.
[Picamera2 sensor-mode selection](https://datasheets.raspberrypi.com/camera/picamera2-manual.pdf)

When the configured manual shutter is at least 0.5 seconds, WANDA sets a
Picamera2 cutoff just before starting the still stream. This permits the
first eligible long exposure. Short exposures keep the existing half-second
white-balance settling window. Compare actual elapsed time and captured
metadata during the Pi bench to measure the selected driver's startup cost.
[Picamera2 request timestamp selection](https://datasheets.raspberrypi.com/camera/picamera2-manual.pdf)

## Run the two-frame WANDA session from the Pi

At the fixed nighttime bench, finish the native ladder and release its camera
process before starting WANDA. Use the selected sensor's advertised model
as `sensor` in the local [source information](#export-one-observation-locally).
Fill in the actual lens and clock source. Include the angular coverage if the
survey used this same sensor, lens, focus, recording mode and cover. Use the
[coverage report selection](#record-a-fixed-camera-coverage-survey) to check
that the frame's recorded imaging profile matches the survey.

From the WANDA checkout, using the Python environment with the Pi camera
bindings, run the session into a new private output directory. Substitute the
shutter and gain that the bench verified for this setup.

```sh
/usr/bin/python3 -Es -m dev_tools.run_pi_first_light /path/to/new-private-run \
    --node-id wanda-fixed-01 --source-info /path/to/local-source.json \
    --exposure-us 5000000 --gain 1
```

Add `--rpicam-listing "$NATIVE_LISTING"` to bind the run to the exact
saved native inventory. With that option, WANDA checks the selected still
mode and source sensor against the listing before opening the camera.
The run then uses the exact libcamera ID and mode. The private report
records the native index, still mode and listing SHA-256 alongside the
actual opened device and completed image evidence.

Use `--probe-native` in place of `--rpicam-listing` to collect and check a
fresh inventory in the same run. Give `--still-mode WIDTH:HEIGHT:BIT_DEPTH`
or use `WANDA_PI_STILL_MODE`. With multiple CSI cameras, also give the exact
`--camera-id` or set `WANDA_PI_CAMERA_ID`.

```sh
/usr/bin/python3 -Es -m dev_tools.run_pi_first_light "$NEW_PRIVATE_RUN" \
    --node-id wanda-fixed-01 --source-info "$SOURCE_INFO" \
    --exposure-us "$VERIFIED_EXPOSURE_US" --gain "$VERIFIED_GAIN" \
    --probe-native --still-mode "$VERIFIED_STILL_MODE"
```

The fresh probe invokes `rpicam-still --list-cameras` before Picamera2 opens
a camera and saves stdout and stderr separately in the private run. Close
other camera applications so the native driver can inspect the modes. The
report records their checksums and the exit status. A nonzero exit, timeout,
output limit, ambiguous selection or sensor or mode mismatch ends the run
before capture and preserves its diagnostic output. A run started from a
saved listing keeps the original listing bytes. Recovery checks the retained
inventory against the original admission when those files are present.

For a motorized lens with `AfMode` and `LensPosition` advertised in the
camera check, add `--focus-dioptres` with the selected position in dioptres.
WANDA selects manual focus and reapplies the same setting after each
still-mode configuration. It verifies the driver-precision position against
the reading in both saved frames.
An unsupported position stops the session before an exposure. A missing
or different readback leaves the original stills available for diagnosis
and fails the session check. For a lens adjusted by hand, leave this
option unset and record its physical focus setting with the survey.
[Picamera2 manual focus controls](https://datasheets.raspberrypi.com/camera/picamera2-manual.pdf)

Add `--max-clock-shift-ms` with a positive bound selected for the observing
run. WANDA reads `NTPSynchronized` from `timedatectl` and pairs the system
UTC clock with `CLOCK_BOOTTIME` before and after capture. The private report
records both readings and the range of possible net changes in UTC offset,
including the time to take each reading. It also checks that the saved frame
start and receipt timestamps fall inside the sampled interval.

A failed or incomplete clock check keeps the frames and makes the checked
session exit 2. Recovery without the closing sample cannot pass the check.
The two samples indicate kernel synchronization at both ends and bound the
net change in clock offset. Absolute UTC accuracy and transient changes
between the samples still require independent timing evidence.
[systemd clock status](https://www.freedesktop.org/software/systemd/man/latest/org.freedesktop.timedate1.html#Properties)
· [Linux clock definitions](https://man7.org/linux/man-pages/man2/clock_gettime.2.html)

The command opens the Pi camera, verifies its advertised sensor, runs two
stills through WANDA's session controller with tracking off, and releases the
camera. It keeps the original JPEGs and same-request evidence in `first-light/`
and copies verified JPEGs into individual bundles under `observations/`.
Open `first-light-report.json` for the exact manifest digests, measured
exposure and gain, and capture timestamps. A failed second shot preserves a
verified first frame. The private report includes the opened libcamera ID.
If a still mode was selected, it records the requested mode alongside the
actual `pi_imaging` metadata for each completed still.
Use a fresh directory to repeat the bench.

Exit 0 means both stills and readbacks passed the session check. The exposure
tolerance is the larger of 1 ms or 1% of the requested shutter. The analogue
gain tolerance defaults to 1% of the requested gain. Supply `--gain-tolerance`
with an absolute difference measured for the selected sensor mode if needed.
Use `0` to require an exact gain readback. Exit 2 preserves the stills and
report when evidence is incomplete or a readback falls outside its tolerance.
Exit 1 means invalid input or a failure writing the report. Review the actual
sky image, timing provenance and measured coverage before choosing a startup
observation.
To repeat the selected exposure remotely on the same camera and image mode,
use the [first-light binding](OBSERVATION_CONTRACT.md#bind-the-archive-to-a-running-wanda-node)
in the private node configuration.

### Recover a still from an interrupted run

After the capture process exits, keep the entire private run directory.
WANDA saves the opened camera, requested settings, and selected optical
evidence before the first exposure. After each still, it flushes the image
and same-request evidence to disk. A run keeps a copy of the exact coverage
survey when one was selected.

```sh
/usr/bin/python3 -Es -m dev_tools.run_pi_first_light "$FIRST_LIGHT_RUN" --recover
```

The same command works with a private copy of the run on a workstation with
the WANDA Python tools. Recovery uses the saved settings and leaves the camera
closed. It verifies each surviving JPEG against the same-frame sidecar, checks
the admitted sensor and settings, and verifies any selected coverage survey.
It preserves a previously committed matching bundle. The recovered report
marks the session incomplete and retains the actual timestamps and metadata
of each verified still. Exit 2 reports this incomplete session even when one
or both stills survived. A second recovery read returns the existing report.

### Record a matched dark control

Once the selected light is saved, block incoming light with an opaque cover.
Keep the camera, focus, sensor configuration and thermal conditions as close
as possible to the light capture. Keep the mount idle for the dark exposure.
Select the exact light `capture_id` from `first-light-report.json`.

```sh
/usr/bin/python3 -Es -m dev_tools.record_pi_dark "$FIRST_LIGHT_RUN" "$NEW_PRIVATE_DARK_DIRECTORY" \
    --capture-id "$LIGHT_CAPTURE_ID" --cover "Opaque lens cap"
```

The command verifies the original light JPEG and its same-request evidence
against the pinned observation bundle before opening the Pi. It takes one
still with the same libcamera ID and sensor mode, requesting the measured
light-frame exposure and analogue gain. The dark receipt verifies both
controls, the crop, transform and decoded dimensions. Zero tolerance is the
default. Supply `--exposure-tolerance-us` or `--gain-tolerance` only when the
bench establishes a suitable absolute tolerance for that setting.

`dark-reference.json` records the light manifest and original image digests,
the dark JPEG and evidence digests, the measured controls, and the
operator's description of the cover. When the pair matches, the report also
compares decoded JPEGs, including the difference in median luminance and
whether the RGB pixels were identical. Use `--region X Y WIDTH HEIGHT` to
measure the same sky patch in both frames, excluding the black ring or nearby
lamps. These diagnostics use encoded JPEG values. The dark JPEG and its sidecar stay
in the private directory. Exit 0 means the recorded settings and imaging
profile matched. Exit 2 preserves a failed or incomplete comparison. Exit 1
reports invalid input or a failure writing the output. Use a new output
directory for each attempt. Use calibrated linear data and matched sensor
temperature for dark-current subtraction.
[Astropy dark-frame guide](https://www.astropy.org/ccd-reduction-and-photometry-guide/notebooks/03-02-Real-dark-current-noise-and-other-artifacts.html)

## Read the WANDA session evidence

For stills saved by a Pi session or the normal WANDA capture action, WANDA
records `.wanda-frame-<image filename>.json` next to the image. The JPEG
and the measured exposure, analogue gain and frame
duration come from the same completed Picamera2 request. The record binds
those controls to the JPEG by SHA-256, byte count and dimensions. Check the
digest before using the values and keep the sidecars on the node until the
observation has a selected private sharing route. Missing controls are null.
The configured manual settings are recorded separately under `requested`.
The `pi_imaging` object records the opened sensor model, sensor output size,
bit depth and orientation transform of the completed still, plus its
`ScalerCrop` in native sensor pixels. Missing fields are null. The decoded
JPEG dimensions stay separate from the sensor mode and crop.
When Picamera2 supplies `LensPosition` for that request, the evidence and
observation retain it as `lens_position_dioptres`. Zero is an infinity
position reading. Check the sharpness of a distant target or the night sky
to verify the actual focus. With a manual lens that supplies no readback,
record and preserve the physical focus setting during the survey and capture.
[Picamera2 sensor configuration](https://datasheets.raspberrypi.com/camera/picamera2-manual.pdf)
· [libcamera ScalerCrop](https://docs.libcamera.org/master/internal-api/namespacelibcamera_1_1controls.html)

`frame_received_at_utc` is when the node received the completed request.
`sensor_timestamp_ns` is the camera's boot-relative sensor timestamp and
`frame_wall_clock_ns` records libcamera's wall-clock value when supplied.
The `raspberry_pi_timing` object records the UTC bound sampled before starting
the still stream and identifies the Pi's first-pixel readout clock. The
exporter subtracts measured exposure from that frame's wall clock. It keeps
an unknown start when the metadata is missing or fails the trigger and receipt
checks. Previously selected v1 bundles keep their recorded timestamps and
file identities.
Preserve the node's clock source and sync status with the observing notes.
The gallery serves images. The sidecars and staging paths are reserved for
local evidence. A JPEG without its matching sidecar is still viewable and
does not establish measured settings.
[Picamera2 request documentation](https://github.com/raspberrypi/picamera2/blob/main/picamera2/request.py)
· [libcamera controls](https://docs.libcamera.org/master/internal-api/namespacelibcamera_1_1controls.html)

### Keep a same-exposure RAW for an optical trial

Enable **Save RAW Files** under the Pi camera's advanced options before
starting the trial. For each still, Picamera2 writes a DNG from the same
completed request as the JPEG and measured controls. WANDA stores it as
`.wanda-frame-<image filename>.dng` beside the JPEG and writes the evidence
JSON last. The JSON's `raw` object identifies the DNG and records its SHA-256
and byte count. Compare both with the local file before reducing the sensor
data. Record the DNG mode and dimensions independently of the JPEG's crop and
pixel grid. [Raspberry Pi same-request example](https://github.com/raspberrypi/picamera2-examples/blob/main/examples/capture_dng_and_jpeg.py)

The RAW file and evidence stay in local storage. The gallery and observation
export continue to serve the selected JPEG. Choose RAW capture only for runs
where linear sensor values are useful and allow disk space for each DNG.

## Export one observation locally

Create a local source information JSON object with `kind: "physical"` and
the identified `sensor`, `lens` and `clock_source` only after verifying that
unit. Optionally include `field_of_view` with numeric `horizontal_deg` and
`vertical_deg` and a `method` string describing an operator-supplied
measurement, or select the surveyed report as described below. Set
`optical_assembly` to `bare` or `enclosed` to record the installed optics.
Set `mirrored` if the stored image is mirrored. For simulated trials use
`{"kind":"simulated","fixture_id":"pi-export-trial"}`.

```sh
python -m dev_tools.export_pi_observation /path/to/image_0001.jpg /path/to/new-local-bundle \
    --node-id wanda-fixed-01 --session-id first-light --source-info /path/to/local-source.json
```

The command checks the JPEG against its adjacent evidence record and stores
the unchanged image bytes with the [observation manifest](OBSERVATION_CONTRACT.md#archived-pi-observation).
Keep the bundle outside source control and use the selected private route
for any actual handoff.

## Qualify a lens and choose the enclosure

Start with the widest compatible lens available. Record its markings, mount
type and back focus and verify infinity focus. Use the intended recording
mode when measuring field of view. With the optical axis vertical, measure
the 90° off-axis boundary around the frame using a level horizon or surveyed
targets at 0° elevation across eight azimuths. Check that the full horizon
circle is inside the active image and record its center, valid radius and
residual distortion. A lens can be useful for the fixed night baseline before it
qualifies for 180° coverage. Repeat the field check with the actual cover
and mounting lip in place to detect clipping, reflections and loss of
contrast before committing to the enclosure geometry.

### Record a fixed-camera coverage survey

Level the camera with the optical axis pointing up. Mark the surveyed zenith
in the original JPEG. Use known target altitudes measured from the local
level, such as a surveyed target track or a calibrated angular fixture. For
each ray, move the controlled target out through the first loss of visibility
or use surveyed targets on both sides of that edge. Retain the nearest
visible and outside altitudes. Ensure that a missing target really lies
outside the usable view by checking its position and brightness independently.
For a natural horizon, distinguish the surveyed 0° level from terrain and
buildings. A strongly tilted view needs its own calibration.
[All-sky camera calibration example](https://arxiv.org/abs/2501.08358)

Set `optics_setup_id` in the source information for the current sensor, lens,
focus, mode and cover. Set `optical_assembly` in both the calibration and
night capture source information. Export the selected calibration JPEG to a
local observation bundle. Create a
private survey JSON file with `node_id`, `provenance`, `bundle` and
`manifest_sha256` as for the other reducers. Supply `optics_setup_id` for the
specific sensor, lens, focus and recording mode, and set `assembly` to `bare`
or `enclosed` to match the recorded optical assembly. Include a `survey_method`,
the surveyed `zenith_xy` and the `cross_ray_tolerance_px` allowed by the physical
marks and alignment.

The `rays` array needs one entry each for 0° (right), 90° (down), 180° (left)
and 270° (up), measured clockwise from image +X. Add the four diagonal rays
to sample the remainder of the horizon. Each entry has `bearing_deg`,
`visible_altitude_deg`, `visible_xy` and `outside_altitude_deg`. Use original
zero-based JPEG coordinates `[x, y]`. Add `horizon_xy` only when you recorded
a visible surveyed 0° target on that ray. If the horizon is the lowest visible
target, use it for both `visible_xy` and `horizon_xy`.

```sh
python -m dev_tools.measure_fixed_fov /path/to/private/survey.json > /path/to/private/coverage.json
```

The report gives a visible lower bound and a bracket for each angular span.
Set `altitude_uncertainty_deg` to the absolute error bound of the angle
measurement when known. The report retains the nominal measurements and
uses the conservative lower bound in the exported field of view. A target
beyond the usable edge establishes an excluded horizon on its ray when the
target's lower altitude bound is at or above 0°.

The horizon summary lists unmeasured bearings, measured rays without a
horizon mark, and measured exclusions. It gives the largest angular gap
between visible marks, the radii and the smallest margin to the JPEG edge.
Eight visible targets establish visibility at those bearings. Inspect the
arcs between them for localized clipping and check glare separately.
Compare bare and enclosed reports with distinct `optics_setup_id` values.
Keep the sensor mode, focus and camera pose fixed when comparing the cover.

The optional `projection_trial` checks the lens projection and true-north
orientation on the same JPEG. Set `projection` to `ARC` (equidistant) or
`ZEA` (equal area), and select positive `max_fit_error_px` and
`max_check_error_px` limits from the target and pixel measurement precision.
Give each `targets` entry an `id`, `role` (`fit` or `check`), `true_azimuth_deg`
clockwise from true north, `altitude_deg` from 0° to below zenith, and `xy`
in the original JPEG. Use at least three fit and two separate check points,
distributed across azimuth and altitude, including near the field edge.
[Celestial projection definitions](https://www.aoc.nrao.edu/~egreisen/AnAII.pdf)

The reducer fits radial scale and image rotation around the surveyed zenith.
It tests both directions of increasing azimuth and records the predicted
pixel and error for each held-out point. It selects the orientation only
when one direction passes both error bounds. Exit 2 preserves the survey
report if the projection misses the bounds or the orientation is ambiguous.
The projection trial describes its surveyed targets. Coverage still comes
from the visible and outside sightings and the intervening horizon checks.

To carry checked orientation into the observation, use the same opaque
`fixed_pose_id` in the calibration frame's source information, the survey
selection and the night capture's source information. Use a new ID and
survey after moving, turning or re-levelling the camera. The archive
includes the selected projection, its true-north bearing in the JPEG and
the maximum error on the separate check points. WANDA web shows **N** in
the **Horizon samples** overlay for that fixed pose.

After verifying the focus and cover are still the same, use the same
`optics_setup_id` for the night observation. Add `coverage_report` with the
absolute local `path` and the exact `sha256` of `coverage.json` to the source
information. The report must belong to the same node and setup. WANDA also
matches the lens, recorded optical assembly, sensor mode, crop, image dimensions
and orientation before including the measured field and the report's digest in
a new observation. If the calibration frame recorded a lens position, the new
frame must report that same value.
The survey can follow the first night if its optics and fixed pose still
match the night frame. Re-export the original JPEG and retain the original
run report when selecting the new [protected startup archive](OBSERVATION_CONTRACT.md#bind-the-archive-to-a-running-wanda-node).
If the recorded profile changes or is incomplete, export the frame without
that coverage reference or survey its actual setup. The coverage files, local
paths and lens/focus notes stay with the private bench record.

The [July 2025 WANDA OWNI concept](https://github.com/AlterMundi/wanda-telescope-HW/blob/0f81dfe306945254a3a008f9a961726fe7b69107/images/wanda-concept.jpg)
shows a dome, a zenith-facing optical stack over a level chassis and a
separate metal attachment. Reuse those interfaces as a starting layout.
Measure the sensor board holes, lens height and diameter, cable exit and
bend clearance, usable dome field and base attachment on the actual kit.
The pinned hardware tree supplies a concept image. The
[parametric pointing envelope](../mount/envelope.py) remains the separate
clearance model for the future moving head.
