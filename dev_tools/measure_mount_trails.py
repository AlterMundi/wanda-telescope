"""Compare matched star images in pinned short and long WANDA exposures."""

import argparse
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from itertools import combinations
import math
from pathlib import Path

import numpy as np
from PIL import Image

from dev_tools.export_pi_observation import load_object
from dev_tools.measure_mount_astrometry import MAX_SELECTION_BYTES, exposure_midpoint, object_list, solve_frame
from dev_tools.pi_raw_plane import load_pi_raw
from mount.equatorial_bench import finite_number
from mount.onstepx_evidence import pinned_file
from utils.observation import OBSERVATION_ID, SHA256_HEX, manifest_bytes
from utils.observation_files import load_archive, read_archive_file


@dataclass
class JpegPlane:
    pixels: np.ndarray

    def patch(self, x0, x1, y0, y1):
        rgb = self.pixels[y0:y1, x0:x1]
        values = rgb @ np.array([0.2126, 0.7152, 0.0722])
        return values, np.any(rgb >= 250, axis=2), np.ones(values.shape, dtype=bool)


def selected_frame(root, item, node_id, kind, media):
    if not isinstance(item, dict) or not isinstance(item.get("bundle"), str) or not item["bundle"]:
        raise ValueError("Select a bundle for each exposure")
    digest = item.get("manifest_sha256")
    if not isinstance(digest, str) or not SHA256_HEX.fullmatch(digest):
        raise ValueError("Select the exact manifest_sha256 for each exposure")
    _, observation, jpeg = load_archive(root / item["bundle"], node_id, digest)
    if observation["provenance"]["kind"] != kind:
        raise ValueError("The exposure provenance differs from the selected provenance")
    midpoint = exposure_midpoint(observation)
    orientation = observation.get("orientation")
    if not isinstance(orientation, dict):
        orientation = {}
    result = {
        "capture_id": observation["capture_id"],
        "midpoint_utc": midpoint.isoformat().replace("+00:00", "Z"),
        "exposure_us": observation["exposure_us"],
        "analogue_gain": observation["analogue_gain"],
        "manifest_sha256": digest,
        "image_sha256": observation["image"]["sha256"],
        "camera_setup": {
            "dimensions_px": [observation["image"]["width_px"], observation["image"]["height_px"]],
            "pi_imaging": observation.get("pi_imaging"),
            "orientation": {key: orientation.get(key) for key in ("pixel_origin", "pixel_x", "pixel_y", "mirrored")},
            **{key: observation["provenance"].get(key) for key in ("sensor", "lens", "optics_setup_id")},
        },
    }
    if media == "dng":
        evidence = item.get("pi_evidence")
        if not isinstance(evidence, str) or not evidence:
            raise ValueError("Select the private pi_evidence file for each DNG exposure")
        plane, result["raw"] = load_pi_raw(root / evidence, observation)
        return result, plane
    with Image.open(BytesIO(jpeg), formats=["JPEG"]) as decoded:
        return result, JpegPlane(np.asarray(decoded.convert("RGB")))


def pixel_center(value):
    if not isinstance(value, list) or len(value) != 2 or any(
        type(component) not in (int, float) or not math.isfinite(component) for component in value
    ):
        raise ValueError("Select a finite [x, y] pixel center in both exposures")
    return tuple(value)


def star_shape(image, center, radius):
    x, y = center
    margin = radius + 5
    height, width = image.pixels.shape[:2]
    if not (margin <= x <= width - 1 - margin and margin <= y <= height - 1 - margin):
        raise ValueError("The aperture and background annulus must fit inside the selected image")

    x0, x1 = math.floor(x - margin), math.ceil(x + margin) + 1
    y0, y1 = math.floor(y - margin), math.ceil(y + margin) + 1
    dy, dx = np.mgrid[y0:y1, x0:x1]
    dx, dy = dx - x, dy - y
    distance = np.hypot(dx, dy)
    levels, clipped, sampled = image.patch(x0, x1, y0, y1)
    aperture = (distance <= radius) & sampled
    annulus = (distance >= radius + 2) & (distance <= margin) & sampled
    if np.any(clipped[aperture]):
        raise ValueError("Selected star has near-saturated pixels")
    background = np.median(levels[annulus])
    noise = max(1.0, 1.4826 * np.median(np.abs(levels[annulus] - background)))
    signal = levels[aperture] - background
    flux = signal.sum()
    if np.max(signal) < 10 * noise or flux < 30 * noise * math.sqrt(signal.size):
        raise ValueError("Selected star has insufficient signal above the local background")
    edge_flux = signal[distance[aperture] > radius - 2].sum()
    if edge_flux > 0.05 * flux:
        raise ValueError("Selected star extends to the aperture edge or has nearby sources")

    # Fit the log of a 2D Gaussian in the bright core. Weight by signal to
    # approximate equal intensity errors and reduce quantization effects.
    core = signal >= max(0.12 * np.max(signal), 5 * noise)
    x_core, y_core = dx[aperture][core], dy[aperture][core]
    weights = signal[core]
    profile = np.column_stack((np.ones_like(x_core), x_core, y_core, x_core**2, x_core * y_core, y_core**2))
    coefficients, _, rank, _ = np.linalg.lstsq(profile * weights[:, None], np.log(weights) * weights, rcond=None)
    _, bx, by, xx, xy, yy = coefficients
    precision = -np.array([[2 * xx, xy], [xy, 2 * yy]])
    if weights.size < 9 or rank != 6 or np.linalg.eigvalsh(precision)[0] <= 0:
        raise ValueError("The stellar profile fit is ill-conditioned")
    covariance = np.linalg.inv(precision)
    centroid = covariance @ [bx, by]
    if np.linalg.norm(centroid) > radius / 3:
        raise ValueError("Selected position is too far from the measured star centroid")
    fitted = np.exp(profile @ coefficients)
    residual = float(np.sqrt(np.mean((weights - fitted)**2)) / np.max(signal))
    return covariance, (centroid + [x, y]).tolist(), residual


def compare_stars(stars, short, long, radius):
    results = []
    for item in stars:
        star_id = item.get("id")
        if not isinstance(star_id, str) or not OBSERVATION_ID.fullmatch(star_id):
            raise ValueError("Each matched star needs a stable ID")
        if any(result["id"] == star_id for result in results):
            raise ValueError(f"Duplicate star ID {star_id}")
        try:
            centers = [pixel_center(item.get(key)) for key in ("short_xy", "long_xy")]
            for result in results:
                for key, center in zip(("short_xy", "long_xy"), centers):
                    if math.dist(center, result[key]) < 2 * radius:
                        raise ValueError("Matched stars must use non-overlapping apertures in both exposures")
            short_shape, short_center, short_residual = star_shape(short, centers[0], radius)
            long_shape, long_center, long_residual = star_shape(long, centers[1], radius)
        except ValueError as error:
            raise ValueError(f"Star {star_id}: {error}") from error

        variances, axes = np.linalg.eigh(long_shape - short_shape)
        anisotropy = float(variances[1] - variances[0])
        axis = axes[:, 1]
        results.append({
            "id": star_id,
            "short_xy": list(centers[0]), "long_xy": list(centers[1]),
            "short_centroid_xy": short_center, "long_centroid_xy": long_center,
            "short_covariance_px2": short_shape.tolist(), "long_covariance_px2": long_shape.tolist(),
            "short_core_fit_rms_fraction_of_peak": short_residual,
            "long_core_fit_rms_fraction_of_peak": long_residual,
            "variance_change_minor_major_px2": variances.tolist(),
            "equivalent_trail_px": math.sqrt(12 * anisotropy),
            "axis_deg_mod_180": math.degrees(math.atan2(axis[1], axis[0])) % 180 if anisotropy else None,
        })
    return results


def measure_selection(root, selection):
    node_id, kind = selection.get("node_id"), selection.get("provenance")
    if not isinstance(node_id, str) or not OBSERVATION_ID.fullmatch(node_id):
        raise ValueError("Invalid observation node ID")
    if kind not in ("physical", "simulated"):
        raise ValueError("Select physical or simulated provenance")
    media = selection.get("media", "jpeg")
    if media not in ("jpeg", "dng"):
        raise ValueError("Select jpeg or dng for both exposures")
    radius = selection.get("aperture_radius_px")
    if type(radius) is not int or not 4 <= radius <= 64:
        raise ValueError("Select an integer aperture_radius_px between 4 and 64")
    stars = object_list(selection.get("stars"), "Matched stars")
    if not stars:
        raise ValueError("Select at least one matched star")

    short, short_image = selected_frame(root, selection.get("short"), node_id, kind, media)
    long, long_image = selected_frame(root, selection.get("long"), node_id, kind, media)
    if short["exposure_us"] >= long["exposure_us"]:
        raise ValueError("The short exposure must be shorter than the long exposure")
    if short_image.pixels.shape != long_image.pixels.shape or (media == "dng" and any(
        short["raw"][key] != long["raw"][key] for key in ("active_origin_xy", "bayer_pattern")
    )):
        raise ValueError("Select exposures on the same pixel grid and with the same dimensions")
    results = compare_stars(stars, short_image, long_image, radius)
    lengths = [result["equivalent_trail_px"] for result in results]
    return {
        "schema": "wanda.mount-trails/v1", "node_id": node_id, "provenance": kind,
        "pixel_grid": "visible-bayer-green-sites" if media == "dng" else "stored-jpeg",
        "short": short, "long": long, "aperture_radius_px": radius, "stars": results,
        "median_equivalent_trail_px": float(np.median(lengths)),
        "range_equivalent_trail_px": [min(lengths), max(lengths)],
    }


def read_series_pair(root, item, node, provenance):
    raw = pinned_file(root, item["path"], item["sha256"])
    directory = (root / item["path"]).resolve(strict=True).parent
    selection = load_object(raw, "Trail pair selection")
    if (selection.get("node_id"), selection.get("provenance")) != (node, provenance):
        raise ValueError("Each trail pair must use the selected node and provenance")
    result = measure_selection(directory, selection)
    if len(result["stars"]) < 3:
        raise ValueError("A trail series needs at least three matched stars per pair")
    return directory, selection, result


def series_camera(pair, exposure):
    frame = pair[exposure]
    raw_grid = frame.get("raw", {})
    return {**frame["camera_setup"], "pixel_grid": pair["pixel_grid"], "gain": frame["analogue_gain"],
            **{key: raw_grid.get(key) for key in ("size_px", "active_origin_xy", "bayer_pattern")}}


def measure_series(root, selection):
    try:
        from astropy.wcs import NoConvergence, WcsError
    except ImportError as error:
        raise ValueError("Install Astropy to check field separation in a trail series") from error

    node, provenance = selection["node_id"], selection["provenance"]
    controls = object_list(selection["controls"], "Short control pairs")
    fields = object_list(selection["fields"], "Long-exposure field pairs")
    limits = selection["criteria"]
    min_exposure, max_control = (limits[key] for key in ("min_long_exposure_us", "max_control_exposure_us"))
    limit, uncertainty, separation = (limits[key] for key in (
        "max_trail_px", "calibration_uncertainty_px", "min_field_separation_deg",
    ))
    if (
        not controls or not fields or type(min_exposure) is not int or type(max_control) is not int
        or not 0 < max_control < min_exposure or not all(map(finite_number, (limit, uncertainty, separation)))
        or uncertainty < 0 or limit <= 0 or not 0 < separation <= 180
    ):
        raise ValueError("Select control and field pairs with positive exposure, trail and field-separation bounds")

    pairs = [read_series_pair(root, item, node, provenance) for item in (*controls, *fields)]
    camera = series_camera(pairs[0][2], "short")
    physical_setup_missing = provenance == "physical" and (
        not camera["optics_setup_id"] or not isinstance(camera["pi_imaging"], dict)
        or not finite_number(camera["gain"]) or camera["gain"] <= 0
    )
    if physical_setup_missing or any(series_camera(pair, exposure) != camera for _, _, pair in pairs for exposure in ("short", "long")):
        raise ValueError("Use the same selected optics, pixel grid and measured gain across the trail series")
    captures = [pair["long"]["capture_id"] for _, _, pair in pairs]
    if len(set(captures)) != len(captures):
        raise ValueError("Select distinct comparison exposures for the controls and long fields")

    control_records = []
    for item, (_, _, pair) in zip(controls, pairs[:len(controls)], strict=True):
        if pair["long"]["exposure_us"] > max_control:
            raise ValueError("A short control pair exceeded the selected maximum control exposure")
        control_records.append({"pair_sha256": item["sha256"], "capture_id": pair["long"]["capture_id"],
                                "max_trail_px": pair["range_equivalent_trail_px"][1]})
    control_floor = max(item["max_trail_px"] for item in control_records)
    allowance = max(uncertainty, control_floor)

    centers, comparisons = [], []
    for item, (directory, pair_selection, pair) in zip(fields, pairs[len(controls):], strict=True):
        frame = {**pair_selection["long"], "wcs": item["wcs"], "wcs_sha256": item["wcs_sha256"]}
        try:
            solution = solve_frame(directory, frame, node, provenance)
        except (WcsError, NoConvergence) as error:
            raise ValueError(f"The long field needs a valid celestial plate solution: {error}") from error
        centers.append(solution.center)
        observed = pair["range_equivalent_trail_px"][1]
        lower, upper = max(0, observed - allowance), observed + allowance
        state = "within_limit" if upper <= limit else "above_limit" if lower > limit else "inconclusive"
        comparisons.append({
            "pair_sha256": item["sha256"], "long": pair["long"], "wcs_sha256": solution.result["wcs_sha256"],
            "center_icrs_deg": solution.result["center_icrs_deg"], "max_trail_px": observed,
            "trail_bounds_px": [lower, upper], "state": state,
            "long_enough": pair["long"]["exposure_us"] >= min_exposure,
        })
    nearest = min((float(left.separation(right).deg) for left, right in combinations(centers, 2)), default=None)
    checks = {
        "enough_fields": len(fields) >= 5,
        "fields_separated": nearest is not None and nearest >= separation,
        "long_exposures": all(item["long_enough"] for item in comparisons),
        "all_fields_within_limit": all(item["state"] == "within_limit" for item in comparisons),
    }
    return {
        "schema": "wanda.mount-trails-series-report/v1", "node_id": node, "provenance": provenance,
        "pixel_grid": camera["pixel_grid"], "criteria": limits, "control_floor_px": control_floor,
        "measurement_allowance_px": allowance, "minimum_field_separation_deg": nearest,
        "controls": control_records, "fields": comparisons, "checks": checks, "trails_series_pass": all(checks.values()),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("selection", type=Path, help="Local JSON selecting an exact exposure pair or a series")
    args = parser.parse_args()
    try:
        path = args.selection.resolve(strict=True)
        raw = read_archive_file(path, MAX_SELECTION_BYTES)
        selection = load_object(raw, "Mount trail selection")
        assess = measure_series if selection.get("schema") == "wanda.mount-trails-series-selection/v1" else measure_selection
        result = assess(path.parent, selection)
        result["selection_sha256"] = sha256(raw).hexdigest()
        output = manifest_bytes(result).decode()
    except (OSError, ValueError, KeyError, TypeError, OverflowError, Image.DecompressionBombError) as error:
        parser.exit(1, f"{error}\n")
    print(output, end="")
    return 2 if result.get("trails_series_pass") is False else 0


if __name__ == "__main__":
    raise SystemExit(main())
