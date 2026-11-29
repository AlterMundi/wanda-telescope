# WANDA observatory roadmap

WANDA is a Raspberry Pi running the Python camera and session backend. First
qualify a fixed node under the night sky, then add a pointing head and connect
the observations to one Holodeck observatory. The [observation contract](OBSERVATION_CONTRACT.md)
lets Holodeck work with recorded data while the optics and mount are measured.

## Existing work reviewed

| Source | What can be reused |
| --- | --- |
| [Pi camera](../camera/implementations/pi_camera.py) and [session controller](../session/controller.py) | Still capture, per-session directories, requested exposure and gain, session progress and a private same-frame libcamera record bound to each still. |
| [Pi mount](../mount/implementations/pi_mount.py) | A single GPIO step sequence and adjustable interval. A two-axis controller has to supply homing, RA/DEC positioning, limit state and tracking. |
| [IPFS design at d629105](https://github.com/AlterMundi/wanda-telescope/blob/d6291054e0769d45c40c2f6f3017c75831d03a37/ipfs-docs/getting-started.md) | Local capture ingestion and downstream Kubo/cluster replication. Keep replication off the capture path. A durable queue may add an optional CID to the immutable observation. Retain the local file until both remote pin status and independent byte/hash readback succeed under the chosen retention policy. |
| [WANDA hardware at 0f81dfe](https://github.com/AlterMundi/wanda-telescope-HW/tree/0f81dfe306945254a3a008f9a961726fe7b69107) | Historical concept imagery. Its history includes an explicitly removed enclosure test STL. The inspected tree and history yielded no qualified GoTo assembly. An as-built drawing and current parts list are still needed. |

The Mac USB pilot demonstrated the local preview and JPEG captures. It
provides a control for the software path. Pi camera mode, exposure readback,
all-sky coverage and mount motion each need their own physical evidence.

## Fixed-camera night baseline

Use the [Pi first-light bench](PI_FIRST_LIGHT.md) to identify the CSI sensor,
measure exposure and qualify the lens before selecting a fixed enclosure.

1. Identify the Pi model, Raspberry Pi OS release, camera, sensor mode, lens
   and available fixed support. Record `rpicam-still --list-cameras` for CSI
   hardware or identify the USB device and its reported controls. Measure
   the installed camera orientation before asking Holodeck to orient it on
   the sky. Use a stable mount and keep motors unpowered for this baseline.
2. After dark, run the current WANDA camera and start a two-frame session
   with tracking off. Start with one exposure that shows identifiable sky
   detail without saturation, then step up to the longest useful exposure
   for that lens and site. Record at least one dark frame at a matching
   controlled setting. Record the requested values separately when using
   automatic or unsupported controls.
3. Verify both files decode, the session finishes and the UTC clock has a
   known source. Retain one completed image with its hash, pixel dimensions,
   orientation, and measured exposure and gain from the same libcamera
   request where available. The physical adapter should use a completed
   request for both image and metadata, release it even on error, and
   publish the manifest only after the file has been written and verified.
   Unknown values stay null. Measure the sensor mode and actual
   `FrameDurationLimits` alongside the requested shutter.
4. For the historical 180° all-sky mode, use an upward-facing lens with the
   horizon circle fully contained in the frame. Confirm coverage using
   horizon control points across azimuths or a surveyed field-angle test.
   Document the image center, valid radius, projection fit and residuals.
   A nominal diagonal field of view does not establish hemisphere coverage.
   The [Pi HQ camera page](https://www.raspberrypi.com/documentation/accessories/high-quality-camera.html)
   lists sensor and lens specifications. WANDA applies the selected sensor's
   mode limits when configuring a still. Measure the delivered exposure on
   the actual camera and mode.

## Optical and mount choices

Start with a **permanently installed all-sky head and an independent narrow
pointing head**. A fixed head keeps its horizon mapping and can continue
capturing through slews and recalibrations of the narrow head. Budget for
another camera, housing and connectivity. Decide whether the two heads share
a node only after checking camera interfaces and acquisition concurrency.
A single swappable head uses fewer components for early tests, with a time
gap and recalibration after each swap. If used, give the interface repeatable
registration surfaces and measure the optical offset after repeated swaps.
Preserve a common removable mounting interface for future modules. Assign
each module its own mass, center-of-mass, clearance and pointing limits.

For the pointing head choose a **two-axis German equatorial mount (GEM)** with
physical polar alignment. RA provides sidereal rotation once aligned. DEC
positions the second axis for a slew. Begin with the
[OpenAstroExplorer](https://github.com/OpenAstroTech/OpenAstroExplorer/tree/a5373d654d3d14ce146800848f2b174f9c0f6e27)
printable mount as a reuse candidate. Inspect its mechanics and electronics
against the as-built payload, bearings, shaft, belt or worm, motors and
drivers before selecting a printable revision.
[OnStepX](https://github.com/hjd1964/OnStepX/tree/dcf7e002a80c9b0fd522f506281e45f0152369b5)
supports GEM configuration and distinct home, park, slew and tracking
operations. Verify the chosen board, drive ratio, axis direction, switches
and pier-side policy before adapting WANDA to its commands.

### OnStepX read-only bench probe

With the drives unpowered and the controller logic powered, use the
known serial device and baud rate from its operator configuration.
Install pySerial in the selected bench environment and use the local
probe on the machine that owns that port.

```sh
python -m pip install pyserial==3.5
python -m dev_tools.probe_onstepx /dev/serial/by-id/SELECTED_DEVICE --baud SELECTED_BAUD
```

The probe checks the product reply before it reads firmware version,
hardware pinmap, packed status and the telescope's reported RA and DEC.
It uses fixed, read-only queries and stops on unexpected framing, replies
or timeouts. Its output records whether the controller reports home,
park and tracking, plus mount geometry, pier side and general error
code. Retain these values and the host UTC readback time next to the
bench measurements. Verify switch positions and pointing independently.

Use a port free of other clients. Opening USB serial can briefly change
DTR or RTS on some hardware, even with both requested low. Keep the
drives unpowered for the connection check and mark emulator runs with
`--simulated`.
[Pinned OnStepX command reference](https://github.com/hjd1964/OnStepX/blob/dcf7e002a80c9b0fd522f506281e45f0152369b5/docs/COMMAND_REFERENCE.md#status)
· [pySerial port behavior](https://pyserial.readthedocs.io/en/latest/pyserial_api.html#serial.Serial.open)

### Publish one local controller readback to the protected node

The operator can collect a bounded-age readback for an authorized reader
without opening the controller from an HTTP request. Use the same selected
port and first verify its product, firmware version and pinmap. In an
existing private directory on the owning node, replace the complete
snapshot with the following command.

```sh
python -m dev_tools.probe_onstepx "$SERIAL_DEVICE" --baud "$SERIAL_BAUD" \
  --output "$PRIVATE_MOUNT_SNAPSHOT"
```

The probe reads packed status before and after the reported RA and DEC, and
writes the result only when that status agrees. RA and DEC are sequential
controller replies. The interval `status_interval_utc` starts after the
opening reply and ends before the closing query. Independently check the
mechanical position and pointing when qualifying a move. A failed refresh leaves the preceding
sample with its original timestamps. Follow the owning node's
[readback binding](OBSERVATION_CONTRACT.md#read-the-mount-through-the-existing-node-grant)
to select the assembly, firmware and maximum age. Use `--simulated`
with an emulator, including in the first end-to-end route check.

### Rehearse the OnStepX movement exchanges

The [motion transport](../mount/onstepx_motion.py) uses an explicitly owned,
already-open serial port with the operator's bounded write timeout. It
checks the selected product, version and pinmap and serializes exchanges.
The caller supplies its current local permit tied to independent position,
clearance, hold, stop and path evidence. GoTo takes the exact native RA/DEC
selected by the caller, reads the target back, and checks the firmware's
predicted arrival pier side. The caller retains the coordinate-frame
conversion, assessed route and valid interval. Recheck both axes with
independent instruments before commissioning a motor command.

The transport distinguishes the unframed single-byte replies to movement
commands from the framed status and coordinate queries. It records the
reply and immediate controller status as an acceptance record. A valid
path requires the expected controller configuration and pier sides and
zero custom tracking offsets. The controller can start tracking as part
of its first GoTo. A stopped-axis measurement and plate-solved image
establish the separate completion result.

A regular stop requests a slew abort and disables tracking, then records
the controller's reported state. A lost or ambiguous reply fences the
transport. The operator confirms the outcome locally using the physical
interlock and an independent reference before creating a fresh transport.
The movement client and physical interlocks have separate acceptance
tests. The HTTP fixture still uses modeled movement.
[Pinned OnStepX command reference](https://github.com/hjd1964/OnStepX/blob/dcf7e002a80c9b0fd522f506281e45f0152369b5/docs/COMMAND_REFERENCE.md#goto--sync--alignment)
· [First-GoTo tracking behavior](https://github.com/hjd1964/OnStepX/blob/dcf7e002a80c9b0fd522f506281e45f0152369b5/src/telescope/mount/goto/Goto.cpp#L103-L108)

```sh
python -m pytest -q tests/test_onstepx_motion.py
```

### Check the moving envelope

The [parametric model](../mount/envelope.py) checks the camera and
counterweight envelopes against a pier and base at sampled RA/DEC poses.
It also computes a lower bound on clearance over the full modeled angle
ranges and can export the closest sampled pose as STEP.
Its [example dimensions](../mount/envelope-example.json) are placeholders.
For the next revision measure the complete moving head
including connectors and cable service loops, weigh it and locate its center
of mass relative to each axis. Record rail and fastener geometry, available
motor and driver models, transmission ratio, bearings and shaft dimensions,
counterweight travel, pole elevation and base footprint.

```sh
python -m pip install build123d==0.13.0
python -m mount.envelope mount/envelope-example.json --step /tmp/wanda-envelope.step
```

Use a separate CAD environment. Model coordinates have +Z up and +Y toward
the elevated celestial pole. RA/DEC angles are mechanical relative to the
modeled home. Each pose can be at most half a grid interval from the nearest
sample along either axis. The model bounds the resulting travel of each
body by its maximum rotation radius times that angle in radians. It adds
both axis contributions for the head and uses RA alone for the
counterweight. Subtracting those travel bounds from the minimum sampled
distances gives the reported continuous lower bound.

Measure the DEC shaft centerline in the carrier at home, before pole tilt.
If it does not pass through the carrier origin, set `dec_axis_offset_yz_mm`
to the measured `[Y, Z]` coordinates of that line. This model keeps DEC
parallel to +X and RA along +Z in the carrier. All head and cable envelope
centers are still home coordinates relative to the carrier origin. The
clearance report and STEP rotate every DEC envelope about the shifted
shaft and keep the RA-only geometry on its existing carrier.
The default is `[0, 0]` for the intersecting-axis example.

Use the optional `geometry_uncertainty_mm` object to account for measured
variation around each envelope. Give one nonnegative value for every named
part, including the base, pier, head, counterweight and any added envelope.
Each value bounds how far any possible occupied point can lie outside its
nominal solid at a given pose. Cover dimension and datum measurement,
assembly play, deflection and cable position where applicable. A zero
records a part whose selected solid already contains the full variation.
Keep the measurements or estimates behind these values with the bench record.
When a nominal offset has measurement uncertainty, reserve up to twice its
transverse error among the allowances for each affected DEC body. The same
home point can shift by that amount when it rotates about the actual pivot.

The reducer subtracts both parts' allowances and the inter-pose travel bound
from each nominal gap. For each pair, `sample_lower_bound_mm` isolates the
allowance at the closest sampled pose. `continuous_lower_bound_mm` also
includes inter-pose travel. When the sample lower bound falls below the
requirement, refining the grid alone cannot certify the selected geometry
and allowances. The travel screen uses the continuous clearance result and
checks that the report retains the input allowances. The STEP shows the
nominal solids at the closest nominal sampled pose.

The command exits 0 when the lower bound meets the requested clearance.
Exit 1 means a sampled pose is below the requirement. Exit 2 means the
nominal samples pass and the continuous bound falls short. Use a smaller
sample interval to tighten the inter-pose bound or find an interference. Reproduce both
cases with `python -m unittest tests.test_mount_envelope` in the CAD environment.
In JSON, `clearance_pass` reports the sampled result and
`continuous_clearance_pass` reports the full-range result.

The baseline calculation covers the camera and counterweight against the
base and pier. Extend it with measured housings, cables and nearby obstacles
for the selected assembly. A STEP envelope is a clearance study.

### Include the counterweight shaft and full adjustment

Measure the counterweight's outside radius and total axial length. Record
the installed center in `counterweight_mm` and the usable center range in
`counterweight_adjustment.center_range_mm`. All arm distances are positive
along −X from the intersection of the RA and DEC axes. Set
`shaft_radius_mm` and `shaft_span_mm` inside `counterweight_adjustment`
for the straight shaft section. Include protruding stops, fasteners and
other nearby obstacles as separately named envelopes when present.

```sh
python -m mount.envelope mount/envelope-counterweight-example.json \
  --step /tmp/wanda-counterweight-envelope.step
```

The simulated [adjustment example](../mount/envelope-counterweight-example.json)
models the full volume occupied by the outside of the counterweight as
its center slides across the selected range. The complete weight length
must fit on the shaft at either end of the adjustment. The sweep checks
the shaft and swept weight against the base, pier and pointing head.
Add explicit clearance pairs for cables, nearby mounts or any other
obstacles. The shaft and weight share an intended contact region.
The STEP includes both envelope solids at the closest sampled axis pose.
Their dimensions describe occupied space. Fastener access, retention,
and the load and holding margin at the chosen balance point still need
physical measurements. [build123d STEP exchange](https://build123d.readthedocs.io/en/latest/how_to/import_export.html#exchange-a-model-with-another-cad-system)

### Check cables and drive housings through the sweep

Use `additional_envelopes` to describe reserved rectangular volumes and
`additional_pairs` to name the components that need separation. The
[clearance example](../mount/envelope-clearance-example.json) deliberately
places a cable on an interfering path. Its dimensions are simulated. Use
`geometry_provenance` to record whether the input uses measurements.

Each envelope takes a unique `id`, an `attachment`, `center_mm` and
`size_mm`. For `world`, measure XYZ with the origin at the bottom center of
the base. For `ra` or `dec`, measure at mechanical home in the untilted
carrier frame, with the origin on the RA axis and the head on +X.
An RA-attached part follows RA alone. A DEC-attached part follows both axes.

Each additional envelope needs at least one explicit pair. Record the pairs
that matter around connectors, drives and the structure. An attachment or
other intended contact can be kept out of the pair list while checking its
neighbors. For a flexible cable, use a volume that contains the measured
loop throughout the travel in its chosen frame. Check the actual cable bend
and connector strain separately.

```sh
python -m mount.envelope mount/envelope-clearance-example.json --step /tmp/wanda-closest-pose.step
```

The report separates sampled clearance and the continuous lower bound for
each pair. For an RA-attached housing against a DEC-attached cable, their
shared RA rotation leaves the gap unchanged. The bound uses the relative
DEC travel only. Contact and overlapping solids have zero clearance, even
when one volume fully contains the other. Reopen the STEP at the closest
sampled pose to inspect all selected volumes. The report includes the input
hash for the bench record.

### Screen mount loads and counterweight placement

Record each moving assembly's mass and center of mass with the final lens,
saddle, fasteners and connectors installed. The [example load trial](../mount/load-example.json)
uses simulated values. Enter actual measurements in a private copy and record
how each was obtained. Two support scales at known positions can locate the
center along one axis from the measured reaction-force ratio. Use additional
orientations for the other coordinates and record the measurement uncertainty.
[Static-equilibrium equations](https://openstax.org/books/university-physics-volume-1/pages/12-1-conditions-for-static-equilibrium)

Use the clearance model's home coordinates before pole tilt, relative to the
carrier origin on the RA axis. RA rotates about +Z. DEC rotates about +X
through the optional `dec_axis_offset_yz_mm` coordinates. The head side is +X.
The counterweight center lies on −X at the
arm in `counterweight_mm`. List each part once with `moves_with: "dec"`
for the head and parts carried by both axes, or `"ra"` for parts carried
by RA alone. Use an absolute mass error and a radius around the measured
center under `mass_uncertainty_kg` and `center_uncertainty_mm`. Use
`additional_axis_torque_bound_nm` for independent bounds such as cable drag
around each axis. Use zero for a gravity-only trial and identify that case
in the bench record. If the DEC offset has measurement uncertainty, include
up to twice its transverse error in each DEC body's center uncertainty.

```sh
python -m mount.static_loads mount/envelope-example.json mount/load-example.json
```

The command uses the exact pole elevation and angle ranges from the
clearance file. It computes the nominal gravity extrema over the continuous
RA/DEC ranges and identifies the peak poses. It adds mass, center and
disturbance bounds to give a conservative static torque for each axis.
The DEC calculation uses the center of mass relative to its own shaft.
The RA calculation includes the head mass carried at the shifted pivot.
It also reports the gravity load carried by each axis and the ideal
counterweight arm for balancing the home-frame X moment. Check that any
new arm lies inside the real counterweight travel and rerun the clearance
model with that arm. Off-axis mass can leave a residual torque, and a
balanced mount still carries the weight of both moving assemblies.
If a clearance report covers adjustable counterweight positions, use the
measured installed center for the load calculation and repeat the holding
check after changing it.

For a holding trial, enter the same `assembly_id` in the load and stop
trials. Use a passing travel report for the exact envelope and the same
evidence provenance. This puts both predicted peak poses inside the travel
selected by the stop and clearance checks.

```sh
python -m mount.static_loads "$ENVELOPE" "$LOAD_TRIAL" \
  --travel-report "$TRAVEL_REPORT" > "$STATIC_LOAD_REPORT"
```

Use the peak poses for the restrained holding and deflection tests. Measure
cable forces and holding margin at the real lever arms. Size the shaft,
bearings and supports from the actual load path and spacing. The calculation
covers static gravity and the supplied disturbance bounds. Acceleration,
wind, braking, printed-part stiffness and power-loss retention each require
their own evidence before a physical slew trial.

### Review a restrained powered holding trial

Use a local restrained bench with equivalent dead weight and an independent
angle reference. Select a proof load, sampling interval, dwell duration and
movement tolerances from the measured assembly and the intended payload.
Record whether the selected powered holding path carried the load through
the dwell without support from the safety restraint or other parts of the
bench. Keep the safety restraint in place. Record when the pose after
unloading has settled. Add the signed torques that the drive must resist,
including gravity and the applied proof load. Leave the drive's reaction
torque out of that sum. Record how this disturbing torque was measured or
derived and include the associated uncertainty.
[Torque convention](https://openstax.org/books/university-physics-volume-1/pages/12-1-conditions-for-static-equilibrium)

Keep a private `wanda.mount-holding-trial/v1` JSON file. Set `schema`,
`provenance` (`measured` or `simulated`), `assembly_id`, `travel_report_sha256`,
`static_load_report_sha256`, and `proof_multiplier` (at least 1). Describe the
selected drive, power and holding setup in `holding_configuration` and the
measurement methods in `angle_measurement` and `torque_measurement`.
Under `axes`, supply one `ra` and one `dec` record with these fields.

| Fields | Recorded values |
| --- | --- |
| `before_deg`, `released_deg` | Both home-relative mechanical angles as `{ "ra": value, "dec": value }`, settled before loading and after release. |
| `angle_uncertainty_deg`, `torque_uncertainty_nm` | Absolute measurement bounds. Use the larger of the two angle uncertainties when the measurements differ. |
| `peak_pose_tolerance_deg` | Allowed deviation on either axis from the modeled peak pose. The pre-load pose and the observed dwell poses must also stay inside screened travel. |
| `minimum_dwell_s`, `max_sample_gap_s` | Minimum loaded observation span and maximum interval between samples. |
| `max_deflection_deg`, `max_creep_deg`, `max_residual_deg` | Tested-axis limits for departure from baseline, variation during the dwell and remaining offset after unloading. |
| `powered_hold_unassisted_verified`, `release_settled_verified` | Boolean bench observations of the powered load path and settling after unloading. |
| `dwell` | At least two ordered entries with `elapsed_s` starting at zero once loaded, `net_torque_nm` in the signed mechanical axis convention and `pose_deg` containing both angles. |

```sh
python -m mount.holding_trial "$HOLDING_TRIAL" "$TRAVEL_REPORT" "$STATIC_LOAD_REPORT"
```

The report checks the weakest recorded net load after torque uncertainty
against the selected multiplier times the modeled static torque bound. The
test direction follows the signed modeled peak. If the nominal peak is zero,
the first torque sample selects the direction. Displacement bounds include
uncertainty at both ends of each comparison. Exit 0 means the recorded
samples met the selected checks on both axes. Exit 2 identifies a failed
bench gate and exit 1 identifies malformed or mismatched evidence. The report
covers the sampled, powered hold near the selected pose in one direction
per axis. Reversed loads, motion between samples, dynamics and retention
without power need separate evidence.

## Simulated motion bench

The [two-axis bench model](../mount/equatorial_bench.py) takes the example
envelope's RA/DEC travel ranges and advances on an explicit model clock.
An operator supplies a simulated local home confirmation before motion.
A coordinated mechanical slew moves both axes, and sidereal tracking advances
RA alone at the nominal rate in the selected mechanical direction. Confirm the
real hemisphere and wiring direction on the assembled mount.
[US Naval Observatory reference](https://aa.usno.navy.mil/downloads/Circular_179.pdf)

A simulated travel-limit or drive-power fault stops the model and invalidates
its reference. Readback retains the last modeled position for diagnosis.
Recovery needs a local acknowledgement with power available and limits clear,
followed by a freshly confirmed home. Stop and elapsed time cannot restart
tracking. Run `python -m pytest -q tests/test_equatorial_bench.py` to replay
these transitions in both RA tracking directions.

The model uses a rectangular mechanical travel range and ideal straight
slews in axis coordinates. The envelope and physical bench still establish
clearance around housings, cable routing and payload. Astronomical GoTo,
pier-side routing and braking behavior require the selected controller and
calibrated hardware. The modeled readback declares simulated provenance.

## Physical acceptance

Treat these as proposed measurable gates for a first bench and sky trial.
Confirm them against the measured payload and focal length before selecting
a fabrication revision or connecting an observation client to motion.

| Function | Evidence to collect |
| --- | --- |
| Load and clearance | Record payload mass and the center-of-mass lever arms. Calculate gravity moments with `m × g × d`, add cable reaction and check the bearing/shaft/fastener load path. Use a restrained bench and equivalent dead weight. Measure deflection and holding margin at the worst pose, creep during a dwell and residual movement afterward. Sweep both axes at low speed and verify clearance with the real cable loops. |
| Hardware safety | Bench-test both axis limits, local motor power cut, and loss-of-power behavior with a restrained payload. Confirm that a limit interrupts travel in the affected direction, the head stays supported and motion needs a deliberate restart. Keep local supervision and test motion within proven stops, including the cable envelope and both allowed pier sides. |
| Homing | Run ten home cycles from differing starting poses, including after a power cycle. Measure repeatability independently, initially targeting at most 0.1°. Require an explicit home or independently verified position before any GoTo. |
| Slew / GoTo | On a narrow camera, use at least five targets distributed across the allowed mount poses and both permitted pier sides. Record commanded coordinates, settle time, solved WCS center and largest angular error. An initial maximum error of 0.25° is subject to the actual field of view and target acquisition margin. |
| Polar alignment | At a fixed site, plate solve short exposures at several measured RA positions while holding DEC. Fit the axis and report its angular separation from the pole of date, the fit residual and its sensitivity to individual frames. Repeat after adjusting the base. |
| Sidereal tracking | Verify correct hemisphere/direction and nominal RA rate of about 15.041 arcseconds per second. With tracking on and guiding off, use at least five 60-second exposures across allowed sky positions. Target at most one pixel of additional elongation per exposure compared with a short exposure of the same field under similar conditions. Record the measurement floor before applying the target. Separately measure signed inter-frame drift with a repeated sequence of one field covering at least one full drive cycle. Use the measured scale or `206.265 × pixel_pitch_um / focal_length_mm` arcsec/pixel to translate the budget. |
| Astrometric readback | Solve narrow-field exposures and retain image ID, UTC, fitted center, rotation and solution residuals. Keep commanded coordinates, controller-reported position and image-derived position separate. Qualify calibrated fisheye readback independently. [Astrometry.net](https://astrometry.net/doc/readme.html) |

The first on-sky deliverable is one real, fixed-camera observation. Mount
motion and remote commands follow after the separate bench and night-sky
gates. Holodeck can first integrate the simulated static bundle and loopback
capture contract, then display a real acquisition from the same observation
contract. Each additional node retains its own camera control and local
storage and contributes completed records with an independent node ID.
Qualify raw sensor output and guiding separately from the first JPEG and
unguided tracking trials.

### Reduce measured stops before choosing travel limits

Use the restrained bench with the intended payload, cable routing and
controller configuration. Mark mechanical home and the hard stops with an
independent angle reference. Record the moving angle at the stop trigger and
the positions through the stationary dwell. Include the furthest point and
any rebound. For a command stop, use the trigger at the owning node. For a
limit switch or power cut, use the corresponding physical event. The
controller's acknowledgement and the axis coming to rest are separate events.
[OnStepX command and limit reference](https://github.com/hjd1964/OnStepX/blob/dcf7e002a80c9b0fd522f506281e45f0152369b5/docs/COMMAND_REFERENCE.md#park--home--limits--status)

Copy the [simulated stop trial](../mount/stop-trial-example.json) to a private
bench record. Record the assembly and angle measurement method. For RA and
DEC in both directions, enter the hard stop angle and trials for a controlled
stop, limit switch and power cut. `positions_deg` starts at the trigger and
ends at the verified rest position, in measured order. Include observed
approach speed, time to rest and the physical recovery checks. Record holding
without motor power, behavior when power returns, local acknowledgement and
independently verified home before allowing normal motion. Select the test
rate, measurement uncertainty and reserve for the actual assembly. Repeat
runs at relevant poses and loads and retain the original traces.

For a measured trial, add `trace_bounds` with a `measurement` description
of the independent angle, time and speed evidence. Set
`interval_uncertainty_s` to an upper bound on the error of each sample
interval. In each run, record `sample_elapsed_s` alongside `positions_deg`,
starting at zero at the trigger and ending at or after the confirmed stop.
Set `motion_speed_upper_deg_s` to an independently established upper
bound on absolute axis speed throughout that interval, including coasting
and rebound. The pre-trigger approach speed alone is insufficient.

```sh
python -m mount.envelope mount/envelope-example.json > /tmp/wanda-clearance.json
python -m mount.travel_limits mount/envelope-example.json /tmp/wanda-clearance.json mount/stop-trial-example.json
```

The reducer ties the stop trial to the exact clearance model and report.
For timestamped traces it adds half the largest possible sample gap times
the speed bound to the recorded peaks. Every instant between two samples
is within half that interval of one of them. The report exposes the sampled
peaks and the additional angular allowance. It rejects traces whose samples
already contradict the speed bound. The reducer compares the latest possible
switch trigger plus worst bounded excursion with the hard-stop and clearance
bounds. The candidate endpoints leave room for command-stop and power-cut
travel before the earliest observed switch, including angle uncertainty
and the selected reserve. A successful screen
returns a candidate rectangle only for the tested conditions. Exit 2 means
the findings preclude a candidate. Exit 1 means the input is invalid.
The older simulated example exercises the sampled-only calculation.

On an assembled mount, use `geometry_provenance: "measured"` for the actual
clearance model and `provenance: "measured"` for the recorded trial. Repeat
the trial after changing the drive, firmware, cable arrangement or payload.
The result is expressed in mechanical home coordinates. Establish the
coordinate and pier-side mapping on the actual controller before applying
the candidate to an astronomical GoTo path.

#### Include failures of the WANDA host and its motion process

After the basic stop trials, use the same restrained assembly to record the
drive inhibit when the WANDA motion process stops responding and when the
WANDA host loses power. Observe the fault trigger, drive inhibit and both
axes using test instruments that keep recording after host power is lost.
Record the retained motion after the fault, including travel before the
inhibit and any rebound before verified rest. Use the per-side recovery
checks for these trials as well.

Add a `watchdog` object to the existing private stop trial with
`timing_measurement`, `timing_uncertainty_s` for each elapsed interval and the
chosen `max_inhibit_delay_s` and `max_rest_delay_s`, both measured from the
fault. In each axis and direction, add `owner_stall` and `host_power_loss` to
`trials`. Keep the existing stop-run fields. Begin `positions_deg` at the
fault. Add `seconds_to_inhibit` and `independent_inhibit_verified`. If the
inhibit time was unavailable, use `null` and leave the verification false.
Use `rest_verified: false` if the retained trace ends before rest is verified.

The same `mount.travel_limits` command adds timing uncertainty to both
delays and reserves room for the largest bounded fault-to-rest excursion,
including movement between samples when the trace supplies those bounds. A missing
cut, a timing failure or an excursion beyond the clearance and stop reserve
precludes a candidate. Review the new, pinned travel report before using its
reduced range in the load and bench reviews. A report generated from the
three basic stop trials omits the `watchdog` result. Keep emulator results
marked `simulated`; physical motion still needs the test on the actual
assembly, drive inhibit and local recovery procedure.

### Review one assembly's proposed operating window

After reducing the stop, load, hold, home and axis trials, review their exact
outputs together. Collect a stationary OnStepX `--configuration` readback
after the last home trial. Keep the baseline readback used by the original
configuration comparison and axis calibration.

Use a private `wanda.mount-bench-review-selection/v1` JSON file. Set
`assembly_id` and `provenance` (`measured` or `simulated`). List the
`pier_sides` the window must cover. Set home-relative `operating_ranges_deg`
and `speed_cap_deg_s`, each with `ra` and `dec` entries. In `reports`, give
each named record a `path` and `sha256`.

| Records | Inputs |
| --- | --- |
| `envelope`, `clearance`, `travel` | The geometry configuration, swept-clearance report, and operating bounds from command stop, limit switch and power cut. |
| `loads`, `holding` | The static load report restricted to that travel and the restrained powered holding report. |
| `configuration`, `baseline_readback`, `current_readback` | The original configuration comparison, its exact current readback, and a newer stationary readback. |
| `homing`, `calibration` | The power and home trial and the axis calibration bound to that configuration and travel. |

For a measured watchdog operating window, add `watchdog_slews` with entries
for `owner_stall` and `host_power_loss`. Each entry selects the original
slew `trial` and its target `calibration` by `path` and `sha256`. The target
may differ between trials. The fitted axes, input readbacks and bound
controller configuration must match the bench calibration. Run the faults
in separate slews and collect the final stationary readback after both trial
readback brackets. Simulated reviews can use the same evidence selection.

```sh
python -m mount.bench_review "$BENCH_SELECTION" > "$BENCH_REVIEW"
```

The report pins the evidence, shows any changed controller settings, and
compares the requested ranges with the overlap between the stop bounds and
the calibrated span on each selected pier side, after applying angular
uncertainty. Each commanded speed cap must have independent coverage in the
selected stops. When the travel report includes watchdog trials, the bench
review retains the worst verified stop excursion and fault-to-rest time for
each axis. Exit 0 means those bench checks passed. Exit 2 retains a
failed check and its bounds, and exit 1 indicates invalid or mismatched
evidence. Verify the actual payload, cables and interlocks at the bench.
Qualify each slew path and measure GoTo accuracy and sidereal tracking with
the trials below before enabling physical remote motion.
When `watchdog_slews` is selected, the bench review reruns both original
traces. It checks the selected pier sides and requires evidence that both
axes reached the proposed operating speeds at each fault trigger.

### Calibrate stationary instrument axes on each allowed pier side

At already qualified stationary poses, measure the two signed mechanical
angles independently from marked home. Keep the same assembly, payload,
controller configuration and angle reference used for the travel report.
Record the angle measurement method with the bench evidence. Use an explicit
operator-selected serial port and configured baud rate. The optional probe
checks that the controller reports an idle GEM, with tracking off and no
fault. It reads `:GX42#` and `:GX43#` before and after the coordinate readback
and checks that the angles and status agree. The operator independently
verifies that the assembly is stationary during measurement.
[OnStepX instrument angle reference](https://github.com/hjd1964/OnStepX/blob/dcf7e002a80c9b0fd522f506281e45f0152369b5/docs/COMMAND_REFERENCE.md#mount-position--tracking--rates)

```sh
python -m dev_tools.probe_onstepx "$DEVICE" --baud "$BAUD" --stationary-axes > "$READBACK"
python -m mount.axis_calibration "$AXIS_SELECTION" "$TRAVEL_REPORT" > "$AXIS_REPORT"
```

The private JSON selection contains `provenance` (`measured` or `simulated`),
`assembly_id`, `travel_report_sha256`, `pier_sides` (any allowed subset of
`east` and `west`), `max_residual_deg` and `measurement_uncertainty_deg` (both
objects with `ra` and `dec`), and `samples`. Each sample supplies a `readback`
path relative to the selection or absolute, its `sha256`, a `role` (`fit`
or `check`) and `mechanical_deg` with independent `ra` and `dec` readings. At
each side, collect at least two distinct fit poses spanning both axes and at
least one separate check pose inside the fitted span. Take measurements across
the intended range and from both approach directions to check for lost motion.

To bind the calibration to the configuration used in the stop trial, add a
`configuration` object to the selection. Set `report` and `report_sha256`
to the successful OnStepX comparison below. Set `current_readback` to an
object with `readback` path and `sha256` for the exact current snapshot
from that comparison. Use `--configuration` for each fit and check sample,
after the selected baseline read. The reducer compares the recorded
firmware and settings for each sample and adds `configuration_binding`
to the calibration report. Keep the configuration and readbacks private.

The reducer fits only a sign and an offset modulo 360 for each axis and side.
It rejects ambiguous direction, inconsistent fits and failed independent
checks. An optional `target` with `pier_side` and `instrument_deg` (`axis1`
and `axis2`) evaluates an already available pair of instrument angles. The
report emits a mechanical candidate only when both axes map uniquely within
the intersection of the fitted span and travel range, with the selected
residual and measurement reserves. Exit 2 reports an unresolved candidate.
Exit 1 reports invalid input or calibration evidence.

The report qualifies a static coordinate mapping under the observed conditions.
Recheck it after a change to gearing, firmware, axis reference or controller
configuration. Qualify sky-coordinate conversion and the whole commanded path
separately, including branch selection, waypoints, flips and running limits.
[OnStepX GoTo stages](https://github.com/hjd1964/OnStepX/blob/dcf7e002a80c9b0fd522f506281e45f0152369b5/docs/GOTO_NOTES.md)

### Compare OnStepX settings with the stop-trial baseline

Keep a private readback from the same controller and configuration used for
the measured stop and recovery trial. Bind that readback to its exact travel
report before changing the controller or moving it to another installation.
At commissioning, collect a new readback on the identified idle GEM with
its drive power disconnected, using the same explicit port and baud.

```sh
python -m dev_tools.probe_onstepx "$DEVICE" --baud "$BAUD" --configuration > "$CURRENT_READBACK"
python -m mount.onstepx_config_check "$BENCH_SELECTION" "$TRAVEL_REPORT" "$REFERENCE_READBACK" "$CURRENT_READBACK"
```

The private selection is a JSON object with `schema` set to
`wanda.onstepx-bench-selection/v1`, the measured trial's `assembly_id` and
`provenance`, and `travel_report_sha256` and `reference_readback_sha256`
for the unchanged files. Use simulated inputs throughout when exercising
the bench with a serial fixture.

The configuration probe brackets two sets of read-only replies with the
packed status and instrument angles. It records axis, meridian, horizon and
overhead settings, step scales, slew periods, pier-side policy, home-sense
offsets and auto-home status. The comparison detects changes to those
readbacks or the firmware identity and allows separate stationary positions.
Exit 2 reports changed settings. Exit 1 reports invalid or mismatched
evidence. [Pinned OnStepX command reference](https://github.com/hjd1964/OnStepX/blob/dcf7e002a80c9b0fd522f506281e45f0152369b5/docs/COMMAND_REFERENCE.md#park--home--limits--status)

Keep the raw limit replies in the firmware's coordinate system. The firmware
rounds the limit values, and its slew periods describe configured step timing.
Verify smaller changes, active limit enforcement, actual per-axis speed, the
compiled axis-2 rate percentage and physical stop directions with the as-built
controller configuration and the independent bench instruments. A match
identifies the observed settings at the two readback times.
[OnStepX limit implementation](https://github.com/hjd1964/OnStepX/blob/dcf7e002a80c9b0fd522f506281e45f0152369b5/src/telescope/mount/limits/Limits.command.cpp)
· [GoTo per-axis rates](https://github.com/hjd1964/OnStepX/blob/dcf7e002a80c9b0fd522f506281e45f0152369b5/src/telescope/mount/goto/Goto.cpp)

### Reduce measured home cycles

After screening stops and clearance, record ten or more supervised local
home cycles with the restrained assembly. Start from different measured
poses on both sides of home for each axis. Record the signed mechanical
angles before motion and again after reaching rest. Use the independent
home reference from the stop trial. Collect an idle `--configuration`
readback at each endpoint so the report can compare controller settings and
capture the controller's home indication separately from the measured pose.
Include a power cycle and independently observe whether the mount stayed
stationary after power returned until the operator initiated homing.
[OnStepX home and status reference](https://github.com/hjd1964/OnStepX/blob/dcf7e002a80c9b0fd522f506281e45f0152369b5/docs/COMMAND_REFERENCE.md#park--home--limits--status)

The private trial uses `schema: "wanda.mount-homing-trial/v1"`. Record its
`assembly_id`, `provenance` (`measured` or `simulated`), `angle_measurement`,
`travel_report_sha256` and `configuration_report_sha256`. Select the exact
current readback from the configuration comparison in
`configuration_readback` (an object with `readback` path and `sha256`).
Enter per-axis `tolerance_deg` and `uncertainty_deg` with `ra` and `dec`
values. The initial repeatability and home-reference target is 0.1° per
axis, including the measurement uncertainty.

Each entry in `cycles` carries a distinct `id`, a `start` and `settled`
record (each with `readback`, `sha256` and independently measured
`mechanical_deg` containing `ra` and `dec`), and
`local_home_started_at_utc` between the two readbacks. For a power cycle,
add `power_cycle` with `off_at_utc`, `restored_at_utc`,
`restored_without_motion` and `evidence` identifying the local record.
Use UTC throughout. Readback paths can be absolute or relative to the trial.

```sh
python -m mount.homing_trial "$HOME_TRIAL" "$TRAVEL_REPORT" "$CONFIG_REPORT" > "$HOME_REPORT"
```

The reducer checks distinct readbacks in time order, matching firmware and
settings, and endpoint positions within the screened travel. It reports
the settled position spread plus twice the measurement uncertainty and
the maximum error from marked home plus one uncertainty. Exit 0 means
the recorded cycles met the selected home tolerance and observed the
power-restore conditions. Exit 2 preserves a valid but unsuccessful trial.
Exit 1 reports invalid or mismatched evidence. The reducer runs offline.
Use the separate path and stop measurements for motion between endpoints.

### Reduce a recorded slew path

At the restrained bench, record both mechanical axes independently of
OnStepX from before motion through verified settle or stop. Use one timebase,
retain the raw readings and controller status, and record the route and
expected waypoints from the selected controller configuration. Include the
initial and final pier sides. A flip may go through an avoidance waypoint
and home, and the near-target correction can add further motion. Record the
whole maneuver. [OnStepX GoTo stages](https://github.com/hjd1964/OnStepX/blob/dcf7e002a80c9b0fd522f506281e45f0152369b5/docs/GOTO_NOTES.md)

Run the offline reducer with the travel report and the axis calibration
report containing the resolved destination for this trial.

```sh
python -m mount.slew_trace "$SLEW_TRIAL" "$TRAVEL_REPORT" "$AXIS_REPORT" > "$SLEW_REPORT"
```

The private JSON trial uses `schema: "wanda.mount-slew-trial/v1"`, the same
`assembly_id` and `provenance` as the reports, and `axis_report_sha256`.
Record `angle_measurement` and `speed_cap_source` with the origin of those
measurements and bounds. Use the following data fields.

- `samples` is the ordered array of `elapsed_s` from zero and `mechanical_deg`
  with unwrapped `ra` and `dec` angles relative to the same home as the travel
  report. Record maximum angle error in `angle_uncertainty_deg` (`ra`, `dec`)
  and timestamp error in `time_uncertainty_s`.
- `speed_cap_deg_s` gives an independently established upper bound for each
  physical axis throughout the recorded maneuver, within the operating rate
  screened by the stop trials. Average motion between recorded samples can
  conceal a faster excursion. Use the commissioned drive rate bound with its
  uncertainty and applicable bench conditions.
- `start_pier_side` is `east` or `west`. `finish` records `state` (`settled`,
  `aborted` or `fault`) and the observed `pier_side` (`east`, `west` or `null`).
  Use `pose_tolerance_deg` (`ra`, `dec`) for endpoint and waypoint checks.
- `waypoints` lists the expected intermediate stops or passage poses, in
  order, with `label`, `mechanical_deg` (`ra`, `dec`) and the zero-based
  `sample_index` where each was observed. Include every applicable waypoint
  from the selected trial plan.

For a configuration-bound axis report, add `started_at_utc` for the
zero-time sample, and `configuration_readbacks` with `before` and `after`.
Each reference contains the `readback` path and `sha256` of a stationary
`--configuration` read. Use the probe's recorded start and finish times
on the trace clock. The entire read must fall outside the trial's time
uncertainty at each end. The reported pier sides and calibrated
endpoints must agree with the independent trace. The
`configuration_bracket` in the result identifies the two readbacks and the
exact controller settings used for the calibration. Keep the continuous
bench record to detect changes between those stationary reads.

The reducer bounds the possible excursion between every pair of readings
using each axis speed cap and the timing and angle errors. An interval can
be unresolved even with both samples inside the travel range. The report
also checks that there was measurable movement, that selected waypoints were
observed, and that the settled destination and pier side agree with the
calibrated candidate. Exit 2 flags a failed or inconclusive trial. Exit 1
flags invalid input or mismatched evidence. This is a review of the recorded
maneuver under its stated conditions. Trajectory prediction, powered
interlocks, horizon limits, actual pier-side geometry, and astrometric
pointing still have their own qualification steps.

For a separate restrained GoTo interruption trial, use `finish.state` of
`aborted` or `fault`. Add `interruption` with `event` (`command_stop` or
`power_cut`), the zero-based `trigger_sample_index` and the independent
`rest_verified` result. Retain samples on a shared timebase from the slew
through the physical trigger and the observed rest of both axes. Use
`interruption.speed_cap_deg_s` (`ra`, `dec`) and `speed_cap_source` for
independent bounds on the post-trigger speeds, including coasting or
rebound. Keep the original speed caps for the powered approach.

The report checks movement on both axes in the interval before the trigger
and keeps the approach inside the candidate operating ranges. After the
trigger, it checks the continuous path against the outer limits with their
clearance reserve. It uses the stricter of the two directional stop budgets
per axis for the excursion from the trigger and time to rest. For an
interruption trial, exit 0 means these checks and independent rest passed.
`slew_trial_pass` stays false because the maneuver did not reach completion.

To rehearse an interruption from `owner_stall` or `host_power_loss`, select
travel evidence that passed the watchdog stop screen. Add `watchdog_inhibit`
inside `interruption`. Record `elapsed_s` on the same clock as the axis
samples, `time_uncertainty_s` for the inhibit timestamp, `verified`, and a
`measurement` description of the independent drive inhibit monitor. Keep
that monitor and the angle recorder powered during the fault. If the cut
could not be timed, retain `null` for `elapsed_s` and `false` for `verified`.
For bench selection, also record `interruption.trigger_speed` with signed
`deg_s`, `uncertainty_deg_s` for both axes, and `measurement` identifying
the independent speed readout synchronized to the fault marker. The lower
bound on each absolute speed must cover the speed proposed for operation.

The report checks that the inhibit was independently observed between the
fault and confirmed rest, accounting for the timestamp uncertainties. It
applies the stricter tested fault-to-inhibit and fault-to-rest bounds from
both directions of each axis, with the selected watchdog limits. A stop can
stay within mechanical clearance and still fail the watchdog check.

### Reduce a narrow-field test offline

Run Astrometry.net `solve-field` with local indexes on the exact JPEG in each
private observation bundle. Keep the `.wcs`, the solve command and index version,
and the match/correspondence files for residual checks. Preserve the original
pixel grid and orientation. The reducer verifies the manifest, JPEG and WCS
hashes and checks the WCS image dimensions. The operator records which solve
belongs to each JPEG, since matching dimensions alone cannot establish that
association. [Astrometry.net solve-field outputs](https://astrometry.net/doc/readme.html#outputs)

Create a private JSON selection with `node_id` and `provenance` set to `physical`
or `simulated` as appropriate. Each frame selects `bundle` (directory with
`latest.json`), `manifest_sha256`, `wcs` (header-only FITS `.wcs` with `IMAGEW`
and `IMAGEH`), and `wcs_sha256`. Relative paths are relative to the selection
file. Get the two digests with `sha256sum` on the selected files.

- `pointing` is an optional array of frames, each with `target_icrs_deg`
  as `[right_ascension_deg, declination_deg]`. Convert the commanded target to
  ICRS first. Keep the original command and timestamped controller readback
  with the trial log.
- `tracking` is an optional array of objects with an `id` and `frames` in
  exposure order. Select at least two distinct exposures of the same field,
  with guiding off and tracking on for the sidereal test. Each frame needs the
  exposure duration and start UTC from the same frame. Record the controller
  mode and actual clock source in the trial log.

Install the optional `astropy` dependency in the measurement environment
(`astropy==7.2.0` was used for qualification) and run the reducer.

```bash
python -m dev_tools.measure_mount_astrometry /path/to/private/trial.json > /path/to/private/measurements.json
```

The report measures great-circle pointing error, scale and positive WCS Y
orientation at the geometric image center. Tracking uses exposure midpoints
in UTC. `reference_sky_offset_xy_px` is the first frame's center projected
through each subsequent WCS and measured relative to that image's center.
`boresight_offset_east_north_arcsec` describes where the telescope's solved
center moved on the sky. The reported peak-to-peak excursion includes any
underlying drift. [Astropy WCS transformations](https://docs.astropy.org/en/stable/api/astropy.wcs.WCS.html)

#### Check a GoTo series with images taken after settling

Select a private `wanda.mount-goto-trial/v1` JSON file. Use the same narrow
optical setup and camera mode throughout. Record the original commands and
their ICRS target conversion, and synchronize the trace, controller reads
and camera evidence to the same UTC timebase. Use at least five commands
distributed across the chosen sky region and the allowed pier sides.

Set `schema`, `node_id`, `assembly_id` and `provenance` (`physical` or
`simulated`). Select `allowed_pier_sides` with `east`, `west` or both as
qualified. Set `max_pointing_error_arcsec`, `min_target_margin_px`,
`max_exposure_delay_s` and `min_target_separation_deg` from the selected
camera, sky coverage and capture sequence. The roadmap's initial
0.25° pointing example corresponds to 900 arcsec.

For each item in `pointings`, in command order, select the following.

| Fields | Recorded values |
| --- | --- |
| `command_id`, `commanded_at_utc`, `target_icrs_deg` | Distinct command ID, the time it was sent and its target as ICRS RA and DEC in degrees. |
| `slew_report`, `slew_report_sha256` | The path and SHA-256 of the configuration-bound report from `mount.slew_trace` for this recorded motion. All reports must use the same travel and controller settings. |
| `settled_readback` | An object with the `readback` path and `sha256` of the same stationary controller read at the end of that slew report. |
| `bundle`, `manifest_sha256`, `wcs`, `wcs_sha256` | The exact post-settle exposure and its WCS, using the frame selection above. Physical exposures require same-frame libcamera UTC start and exposure. |
| `solution_uncertainty_arcsec` | A nonnegative angular bound from reviewing the plate solution and its association with the original image. |

```sh
python -m dev_tools.measure_mount_goto "$GOTO_TRIAL" > "$GOTO_REPORT"
```

The report keeps the commanded coordinates, controller-reported coordinates
and plate-solved center distinct. It measures the pointing error plus the
selected solution uncertainty and checks the projected target's distance
from the nearest image edge. It also checks command and readback order,
the time from the end of the settled read to exposure, the angular
separation between selected targets, and coverage of each selected pier
side. Keep the original command and path logs to review events between
the selected measurements.

To check a protected serial rehearsal, add `motion_bench` with the `path`
and `sha256` of the pinned simulated bench review used by the fixture. For
each pointing, add `motion_status` with the following fields.

- `path` and `sha256` select the full JSON response from the submitting
  actor's authenticated `GET /api/observatory/v1/mount/commands?operation_id=ID`.
- `command` is the original request object with the same operation ID as
  `command_id`.
- `native_target` is the operator's selected OnStepX target with `ra`, `dec`
  and `pier_side`. Retain the conversion to the separately selected ICRS
  coordinates in the trial log.

The reducer matches the retained acceptance to the original request and
the same bench, travel and controller configuration records. It checks the
firmware, native destination and pier sides, and the observed UTC interval
of the wire exchange against the trace and settled readback. The response
records wire acceptance. The independent trace and exposure establish the
observed motion and pointing. Use the existing actor-scoped route to check
authorization when collecting the response. This check supports the
simulated serial fixture.

Exit 0 means all selected measurements met the limits. Exit 2 preserves
the report for a failed or inconclusive series. Exit 1 identifies
inconsistent or mismatched evidence. The reducer is offline and measures
the selected series. Powered interlocks, tracking and remote command
authorization have their own acceptance tests.

#### Verify the mechanical sidereal rate and exposure timing

With the mount locally supervised on one qualified pier side, record
home-relative RA and DEC angles independently of the controller. Coordinate
the angle recorder and the node on the same UTC timebase. Collect at least
three distinct OnStepX `--output` snapshots over the run. Keep each snapshot
under a distinct filename. Associate one independent measurement with each
snapshot. Its timestamp and uncertainty must fit inside the interval
between the two agreeing packed status readings.
[OnStepX packed status](https://github.com/hjd1964/OnStepX/blob/dcf7e002a80c9b0fd522f506281e45f0152369b5/docs/COMMAND_REFERENCE.md#gu-status-characters)

Use a private `wanda.mount-tracking-rate-trial/v1` JSON file.

| Fields | Recorded values |
| --- | --- |
| `schema`, `node_id`, `assembly_id`, `provenance`, `pier_side` | Selected node and assembly, `physical` or `simulated`, and `east` or `west`. |
| `travel_report`, `travel_report_sha256` | Path and digest of the exact passing travel screen for this assembly. |
| `ra_tracking_sign` | Expected mechanical RA direction, +1 or −1, established for the selected hemisphere and axis wiring. |
| `angle_measurement`, `angle_uncertainty_deg`, `time_uncertainty_s` | Description of the independent readout, per-axis angular bounds under `ra` and `dec`, and the absolute timestamp error including synchronization error. |
| `speed_cap_source`, `speed_cap_deg_s` | Independent speed bound covering the complete maneuver, with `ra` and `dec` within the screened rates. |
| `min_duration_s`, `max_gap_s`, `max_ra_rate_error_arcsec_s`, `max_dec_excursion_arcsec` | Selected span, sampling and mechanical error budgets. |
| `samples` | Ordered items with `readback` path, `sha256`, `measured_at_utc`, and independent `mechanical_deg` for both axes. |
| `exposures` | Optional items with `bundle` and `manifest_sha256` for the selected WANDA exposures. |

```sh
python -m mount.tracking_rate "$TRACKING_TRIAL" > "$TRACKING_REPORT"
```

The report checks for the tracking flag, the selected GEM pier side, an
unparked state, and the absence of a reported fault, GoTo, homing, guiding,
tracking-model compensation or alternate tracking rate at the selected
samples. It preserves the raw flags. Independent angles give the signed
mean RA rate and its uncertainty interval, and the largest observed DEC
excursion with measurement uncertainty. The same speed bound used in the
slew-path check constrains travel between samples. Exact camera records
identify selected exposures that fit entirely between the outer
measurements after allowing for timestamp uncertainty. Physical frames
require same-frame libcamera exposure and UTC start.

Exit 0 means the measurements meet the selected checks. Exit 2 preserves a
failed or inconclusive run, and exit 1 indicates invalid evidence. The state
checks cover the sampled intervals. Evaluate sky drift and in-exposure
elongation with the separate image-based tests below.

#### Separate tracking drift from the fundamental drive error

For an unguided run with a known worm or transmission period, add
`drive_period` to that `tracking` entry. Set `period_s` and `period_source`
using an independent reference such as time between passages of a drive
index. Record whether firmware periodic-error correction was enabled.
Capture a continuous sequence of the same field for at least two full periods,
with the same optics and camera mode. Keep both the exposure length and any
gap between midpoints at or below one quarter of the selected period. Allow
enough samples to estimate the model before the final cycle and test it there.
[PHD2 periodic error](https://openphdguiding.org/man-dev/Supplemental_Info.htm)

The reducer jointly fits the east and north linear drift and one sinusoid
at the supplied period. It averages the sinusoid over each measured exposure
window. `drive_model.fit` reports signed drift in arcsec/min, the peak-to-peak
fundamental in arcsec, and residual RMS for both the full fit and the final
period held out of training. The fundamental describes only the component at
the selected frequency. Compare the residuals, raw excursions and measured
image trails before drawing conclusions about higher-frequency errors or
attributing the motion to the drive. Insufficient coverage leaves the fit null
and preserves the raw results.

To link the sky analysis to the mechanical trial, include every sky frame
under `exposures` in the `mount.tracking_rate` selection. In the matching
astrometry `tracking` entry, set `mechanical_tracking` with the `path` and
`sha256` of the passing rate report and the selected `assembly_id` and
`pier_side`. The astrometry CLI then verifies the node, provenance, capture
IDs, manifest and JPEG digests, and full shutter intervals. Each selected
exposure must fit inside the mechanical measurement window after the clock
uncertainty is applied. The report retains the rate report digest and number
of matched exposures. Controller state is observed at the selected samples.

### Measure polar alignment from an RA sweep

After the mechanical travel and recovery trials, choose a clear arc on one
pier side. Keep the base fixed and hold DEC, with tracking and guiding off.
Independently record the mechanical position at each settled pose. Plate
solve at least four short frames with the same camera, pixel geometry and
orientation. Use a field offset from the pole so rotating RA visibly moves
the solved image center. Spread the poses across the available bench-qualified
arc, record exposure midpoints, and repeat with the same setup after any
physical adjustment.
[PHD2 static polar alignment method](https://openphdguiding.org/man/Tutorials.htm#PHD2_Static_Polar_Alignment_(SPA)_Tool)

Use the same `node_id`, `provenance` and exact bundle/WCS fields described
above. Add `mechanical_deg` (`ra`, `dec`) to each member of `frames`, and
select `site` with `latitude_deg`, `longitude_deg` and WGS84 `height_m`. An
optional `atmosphere` uses measured `pressure_hpa`, `temperature_c`,
`relative_humidity` (fraction) and representative `wavelength_um`. Without it,
the report uses geometric horizontal coordinates. Keep the site, sensor-time
checks, optical setup and raw measurements in the private trial record.

Set `criteria` with `min_sweep_deg`, `max_dec_excursion_deg`,
`max_phase_residual_deg`, `max_circle_residual_arcsec`,
`max_axis_spread_arcsec` and `max_polar_error_arcsec` for the planned test.
Use the actual accuracy of the angle and plate-solve measurements to set the
tolerances. The reducer uses Astropy's local Earth-orientation data.

```sh
python -m dev_tools.measure_polar_alignment /path/to/private/polar-trial.json > /path/to/private/polar.json
```

The reducer transforms each solved center into the site's horizontal frame
at its own exposure midpoint. It fits a small circle whose normal estimates
the RA axis, then compares it with the pole of date for the site's hemisphere.
The report gives the axis and pole altitude and azimuth, their angular
separation, the residual from the circle, and the largest shift when leaving
out one frame. It checks agreement between the recorded RA movement and the
sky rotation. Exit 2 reports a criterion outside tolerance and exit 1 reports
invalid evidence. Account for refraction, flexure and plate-solve residuals
when interpreting a physical measurement.
[Astropy AltAz](https://docs.astropy.org/en/stable/api/astropy.coordinates.AltAz.html)
· [Astropy CIRS](https://docs.astropy.org/en/stable/api/astropy.coordinates.CIRS.html)

### Measure elongation within an exposure

Capture a nearby short reference of the same field with the same camera mode,
gain, focus, orientation and JPEG processing. Use bright, isolated stars with
unsaturated cores. Keep the original pixel grids. Verify the star matches
visually or with the plate solve and preserve the original images and matches.

Create a private JSON selection with `node_id`, `provenance` (`physical` or
`simulated`), `short` and `long` (each with `bundle` and `manifest_sha256` as
above), `aperture_radius_px`, and a `stars` array. Each entry needs an `id`,
`short_xy` and `long_xy`. Use zero-based pixel centers `[x, y]` measured in the
unscaled JPEG, with x right and y down. The two centers can differ. Select
several stars per field for a sky trial and leave room for the aperture and
its surrounding five-pixel background margin.

```bash
python -m dev_tools.measure_mount_trails /path/to/private/pair.json > /path/to/private/trails.json
```

The tool subtracts local background and fits a weighted Gaussian to each
stellar core. It reports shifts in centroid, the short and long fit
covariances, core fit residuals, and an equivalent line length and axis for
each star. The line estimate uses the difference between the eigenvalues of
the long-minus-short covariance. For a constant-rate straight trail of
length `L`, the convolution adds `L² / 12` variance along the trail. This
comparison discounts isotropic seeing changes. The estimated length is an
approximation on the decoded JPEG and the angle is modulo 180°. Trailing,
anisotropic optical changes, JPEG processing and sampling can produce similar
changes in a fit. [Trail model](https://arxiv.org/abs/1209.6106)

Check the per-star agreement and core residuals. Run pairs of nearby short
exposures with slightly different durations to measure the floor of the same
camera and processing. Repeat trials near the one-pixel target and leave them
inconclusive if the control variation could change the outcome. Preserve
linear sensor frames where JPEG processing prevents the required precision.

For the local RAW comparison, capture each frame with **Save RAW Files**
enabled and export its JPEG observation as usual. Add `"media": "dng"` to
the trail selection and add `pi_evidence` to `short` and `long`, with the
path to each local `.wanda-frame-<image filename>.json` beside its DNG.
Run the same command on a workstation with `rawpy` installed. The reducer
checks the manifest, JPEG, capture record, measured controls and DNG as one
selection. Exposure and gain come from the same-frame evidence JSON.
[Pi capture and export](PI_FIRST_LIGHT.md#keep-a-same-exposure-raw-for-an-optical-trial)

Use coordinates in the unrotated visible Bayer grid with top-left origin.
The reducer uses the native green sites, subtracts their black levels and
normalizes their ADC ranges without interpolation, white balance or gamma.
The reported sizes, Bayer patterns and visible origins describe the sensor
grid. Lengths and the aperture radius are in sensor pixels. Match the plate
scale on that grid before comparing measurements with a JPEG-based budget.
Keep the camera mode and processing fixed for the short-exposure controls.
A stellar profile with too few usable green samples needs more sampling or
a different measurement. [RawPy Bayer access](https://letmaik.github.io/rawpy/api/rawpy.RawPy.html)

#### Evaluate a series of long exposures against the short controls

Use the same command with a private JSON selection whose `schema` is
`wanda.mount-trails-series-selection/v1`. Set `node_id` and `provenance`,
and list short-to-short pairs in `controls` and short-to-long pairs in
`fields`. Each entry selects a pair JSON by `path` and `sha256`. Each field
also selects the long exposure's `wcs` file, relative to its pair JSON, and
`wcs_sha256`. Use Astropy to verify distinct field centers. Select at least
three isolated stars per pair. Use the same camera setup, gain and pixel
grid throughout. Physical series retain the Pi imaging profile and
`optics_setup_id`.

In `criteria`, choose `min_long_exposure_us`, `max_control_exposure_us`,
`max_trail_px`, `min_field_separation_deg` and `calibration_uncertainty_px`.
For the initial sky trial the roadmap calls for at least five fields and
60-second exposures. Set the trail limit and independently established
calibration uncertainty on the actual sensor or JPEG grid used by the
series. Preserve the short control and calibration conditions alongside
the selected files.

The series uses the largest observed equivalent trail in the short controls
as a measurement floor. Each long field's largest measured trail gets an
allowance equal to the greater of that floor and the calibration uncertainty.
A field meets the limit if the upper bound fits within it, exceeds the limit
if the lower bound is above it, and stays inconclusive if the bounds overlap
the limit. Exit 0 requires at least five sufficiently separated fields, their
required long exposure durations, and upper bounds within the target.
Exit 2 retains a failed or inconclusive report. Exit 1 identifies invalid or
mismatched evidence. The report evaluates image elongation at the sampled
fields. Use the separate mechanical and inter-frame checks for the axis rate
and sky drift.
