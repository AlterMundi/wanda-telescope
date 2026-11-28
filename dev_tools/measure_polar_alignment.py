"""Estimate the polar axis from a plate-solved, RA-only rotation of the mount."""

import argparse
from hashlib import sha256
import math
from pathlib import Path

from PIL import Image

from dev_tools.export_pi_observation import load_object
from dev_tools.measure_mount_astrometry import MAX_SELECTION_BYTES, exposure_midpoint, object_list, solve_frame
from mount.equatorial_bench import finite_number
from utils.observation import OBSERVATION_ID, manifest_bytes
from utils.observation_files import read_archive_file


def bounded(values, key, low, high, *, include_low=False):
    number = values.get(key)
    if not finite_number(number) or not low <= number <= high or (number == low and not include_low):
        raise ValueError(f"Invalid {key}")
    return number


def site_frames(site, atmosphere):
    from astropy import units as u
    from astropy.coordinates import AltAz, EarthLocation

    latitude = bounded(site, "latitude_deg", -90, 90, include_low=True)
    longitude = bounded(site, "longitude_deg", -180, 180, include_low=True)
    altitude = bounded(site, "height_m", -600, 10_000, include_low=True)
    if latitude in (-90, 0, 90):
        raise ValueError("This reduction needs a site between the equator and a pole")
    location = EarthLocation.from_geodetic(lon=longitude * u.deg, lat=latitude * u.deg, height=altitude * u.m)
    weather = {}
    if atmosphere is not None:
        weather = {
            "pressure": bounded(atmosphere, "pressure_hpa", 0, 1100) * u.hPa,
            "temperature": bounded(atmosphere, "temperature_c", -90, 60, include_low=True) * u.deg_C,
            "relative_humidity": bounded(atmosphere, "relative_humidity", 0, 1, include_low=True),
            "obswl": bounded(atmosphere, "wavelength_um", 0, 2) * u.um,
        }
    return latitude, location, AltAz(location=location, **weather)


def plane_normal(vectors, pole):
    import numpy as np

    _, singular, components = np.linalg.svd(vectors - vectors.mean(axis=0), full_matrices=False)
    if len(singular) < 3 or singular[1] <= 1e-8:
        raise ValueError("The selected sky positions do not constrain a rotation axis")
    axis = components[-1]
    return axis if axis @ pole >= 0 else -axis


def angle_arcsec(a, b):
    import numpy as np

    return math.degrees(math.atan2(float(np.linalg.norm(np.cross(a, b))), float(a @ b))) * 3600


def altaz_degrees(vector):
    north, east, up = map(float, vector)
    return math.degrees(math.atan2(up, math.hypot(north, east))), math.degrees(math.atan2(east, north)) % 360


def frame_optics(frame):
    record = frame.observation
    provenance = record["provenance"]
    return (
        frame.result["image_size_px"], record.get("pi_imaging"), record.get("orientation"),
        *(provenance.get(key) for key in ("sensor", "lens", "optics_setup_id")),
    )


def measure_alignment(root, selection):
    from astropy import __version__ as astropy_version
    from astropy import units as u
    from astropy.coordinates import AltAz, CIRS, SkyCoord
    from astropy.time import Time
    from astropy.utils import iers
    import numpy as np

    node, kind = selection.get("node_id"), selection.get("provenance")
    if not isinstance(node, str) or not OBSERVATION_ID.fullmatch(node) or kind not in ("physical", "simulated"):
        raise ValueError("Select the node and physical or simulated evidence")
    latitude, location, local_frame = site_frames(selection["site"], selection.get("atmosphere"))
    thresholds = selection["criteria"]
    min_sweep = bounded(thresholds, "min_sweep_deg", 0, 360)
    max_dec = bounded(thresholds, "max_dec_excursion_deg", 0, 360, include_low=True)
    max_phase = bounded(thresholds, "max_phase_residual_deg", 0, 180)
    max_residual = bounded(thresholds, "max_circle_residual_arcsec", 0, 3600)
    max_spread = bounded(thresholds, "max_axis_spread_arcsec", 0, 3600)
    max_error = bounded(thresholds, "max_polar_error_arcsec", 0, 3600 * 90)
    items = object_list(selection.get("frames"), "Polar alignment frames")
    if len(items) < 4:
        raise ValueError("Select at least four distinct plate-solved exposures")

    ra, dec, frames, midpoints = [], [], [], []
    for item in items:
        angles = item["mechanical_deg"]
        ra.append(bounded(angles, "ra", -360, 360, include_low=True))
        dec.append(bounded(angles, "dec", -360, 360, include_low=True))
        frame = solve_frame(root, item, node, kind)
        midpoint = exposure_midpoint(frame.observation)
        if midpoints and midpoint <= midpoints[-1]:
            raise ValueError("Polar alignment midpoints must be strictly increasing")
        frames.append(frame)
        midpoints.append(midpoint)
    if len({frame.result["capture_id"] for frame in frames}) != len(frames):
        raise ValueError("Select distinct polar-alignment captures")
    optics = frame_optics(frames[0])
    if any(frame_optics(frame) != optics for frame in frames[1:]):
        raise ValueError("Use one unchanged optical setup, image mode and orientation")
    if any(abs(a - b) >= 180 for a, b in zip(ra, ra[1:])):
        raise ValueError("Select successive RA positions separated by less than 180°")

    with iers.conf.set_temp("auto_download", False):
        times = Time(midpoints)
        centers = SkyCoord([frame.center for frame in frames]).transform_to(local_frame.replicate_without_data(obstime=times))
        # The CIRS pole of date is geometric. The recorded boresights can include refraction.
        pole_of_date = SkyCoord(ra=0 * u.deg, dec=math.copysign(90, latitude) * u.deg,
                                frame=CIRS(location=location, obstime=times[0]))
        pole = pole_of_date.transform_to(AltAz(location=location, obstime=times[0])).cartesian.xyz.value
    vectors = centers.cartesian.xyz.value.T
    if not np.isfinite(vectors).all() or not np.isfinite(pole).all():
        raise ValueError("Expected finite local sky directions")
    axis = plane_normal(vectors, pole)
    distances = np.degrees(np.arccos(np.clip(vectors @ axis, -1, 1)))
    circle_residual = (distances - distances.mean()) * 3600
    spread = max(angle_arcsec(axis, plane_normal(np.delete(vectors, i, axis=0), pole)) for i in range(len(vectors)))
    # Project each direction into the fitted equatorial plane and unwrap from the first pose.
    radial = vectors - (vectors @ axis)[:, None] * axis
    angles_deg = np.degrees(np.unwrap(np.arctan2(np.cross(radial[0], radial) @ axis, radial @ radial[0])))
    travel_deg = np.asarray(ra) - ra[0]
    sign = min((-1, 1), key=lambda direction: float(np.max(np.abs(angles_deg - direction * travel_deg))))
    phase_residual = float(np.max(np.abs(angles_deg - sign * travel_deg)))
    residual = float(np.max(np.abs(circle_residual)))
    sweep, dec_excursion = max(ra) - min(ra), max(dec) - min(dec)
    polar_error = angle_arcsec(axis, pole)
    axis_alt, axis_az = altaz_degrees(axis)
    pole_alt, pole_az = altaz_degrees(pole)
    findings = [message for failed, message in (
        (sweep < min_sweep, "RA sweep was smaller than the selected span"),
        (dec_excursion > max_dec, "DEC moved beyond the selected tolerance"),
        (phase_residual > max_phase, "Sky rotation disagrees with the recorded RA poses"),
        (residual > max_residual, "Sky positions do not fit the selected circle residual"),
        (spread > max_spread, "Omitting individual observations changes the estimated axis too much"),
        (polar_error > max_error, "Estimated polar error exceeds the selected tolerance"),
        (float(centers.alt.deg.min()) < 5, "A sampled field is too close to the horizon for this measurement"),
    ) if failed]
    return {
        "schema": "wanda.mount-polar-alignment/v1", "input_provenance": kind, "node_id": node,
        "pole": "north" if latitude > 0 else "south", "refraction_applied": selection.get("atmosphere") is not None,
        "astropy_version": astropy_version, "iers_auto_download": False,
        "pole_reference_at_utc": midpoints[0].isoformat(),
        "axis_alt_az_deg": [axis_alt, axis_az], "pole_alt_az_deg": [pole_alt, pole_az],
        "pole_minus_axis_alt_az_deg": [pole_alt - axis_alt, (pole_az - axis_az + 180) % 360 - 180],
        "polar_error_arcsec": polar_error, "max_circle_residual_arcsec": residual,
        "max_leave_one_out_axis_shift_arcsec": spread, "max_ra_phase_disagreement_deg": phase_residual,
        "mechanical_ra_sweep_deg": sweep, "mechanical_dec_excursion_deg": dec_excursion,
        "passed": not findings, "findings": findings,
        "samples": [{**frame.result, "midpoint_utc": midpoint.isoformat(), "mechanical_deg": item["mechanical_deg"],
                     "circle_residual_arcsec": float(circle_error)}
                    for frame, midpoint, item, circle_error in zip(frames, midpoints, items, circle_residual)],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("selection", type=Path)
    args = parser.parse_args()
    try:
        from astropy.wcs import NoConvergence, WcsError
    except ImportError:
        parser.exit(1, "Install Astropy in the measurement environment to use this command.\n")
    try:
        path = args.selection.resolve(strict=True)
        raw = read_archive_file(path, MAX_SELECTION_BYTES)
        report = measure_alignment(path.parent, load_object(raw, "Polar alignment selection"))
        report["selection_sha256"] = sha256(raw).hexdigest()
        result = manifest_bytes(report).decode()
    except (OSError, ValueError, KeyError, TypeError, OverflowError, WcsError, NoConvergence, Image.DecompressionBombError) as error:
        parser.exit(1, f"{error}\n")
    print(result, end="")
    return 0 if report["passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
