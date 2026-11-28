"""Bound clearance over a German equatorial mount envelope and optionally export STEP."""
import argparse
import json
import math
from pathlib import Path

from build123d import Align, Axis, Box, Compound, Cylinder, export_step, import_step


REPORT_RESOLUTION_MM = 0.001


def sample_angles(bounds, max_step):
    start, stop = bounds
    if not all(map(math.isfinite, (start, stop, max_step))) or start >= stop or max_step <= 0:
        raise ValueError("Axis limits must be finite and increasing and the sampling step positive")
    count = math.ceil((stop - start) / max_step)
    return [start + (stop - start) * index / count for index in range(count + 1)]


def half_grid_step_radians(angles):
    return math.radians(max(end - start for start, end in zip(angles, angles[1:])) / 2)


def part_motion_bounds(head_size, head_offset, weight, ra_angles, dec_angles):
    # Use the arc length as an upper bound on the travel of any material point
    # from the closest grid pose. For the head, sum the DEC and RA contributions.
    ra_delta = half_grid_step_radians(ra_angles)
    dec_delta = half_grid_step_radians(dec_angles)
    half_x, half_y, half_z = (dimension / 2 for dimension in head_size)
    head_dec_radius = math.hypot(half_y, half_z)
    head_ra_radius = math.hypot(head_offset + half_x, head_dec_radius)
    weight_radius, weight_length, weight_offset = weight
    weight_ra_radius = math.hypot(weight_offset + weight_length / 2, weight_radius)
    return {
        "head": ra_delta * head_ra_radius + dec_delta * head_dec_radius,
        "counterweight": ra_delta * weight_ra_radius,
    }


def check_envelope(parameters, step_path=None):
    tilt = parameters["pole_elevation_deg"]
    if not 0 < tilt < 90:
        raise ValueError("Pole elevation must be between 0 and 90 degrees")

    pivot_z = parameters["pivot_height_mm"]
    base_width, base_depth, base_height = parameters["base_mm"]
    pier_radius, pier_top = parameters["pier_mm"]
    head_size = parameters["head_envelope_mm"]
    head_offset = parameters["head_offset_mm"]
    weight_radius, weight_length, weight_offset = parameters["counterweight_mm"]
    minimum = parameters["minimum_clearance_mm"]
    lengths = (pivot_z, base_width, base_depth, base_height, pier_radius, pier_top,
               *head_size, head_offset, weight_radius, weight_length, weight_offset, minimum)
    if not all(math.isfinite(value) and value > 0 for value in lengths):
        raise ValueError("Envelope dimensions and minimum clearance must be finite and positive")
    if not base_height < pier_top < pivot_z:
        raise ValueError("The base, pier top and polar pivot must be in increasing height order")

    base = Box(base_width, base_depth, base_height, align=(Align.CENTER, Align.CENTER, Align.MIN))
    pier = Cylinder(pier_radius, pier_top - base_height, align=(Align.CENTER, Align.CENTER, Align.MIN))
    pier = pier.translate((0, 0, base_height))
    head = Box(*head_size).translate((head_offset, 0, 0))
    weight = Cylinder(weight_radius, weight_length).rotate(Axis.Y, 90).translate((-weight_offset, 0, 0))

    def orient(shape, ra):
        return shape.rotate(Axis.Z, ra).rotate(Axis.X, tilt - 90).translate((0, 0, pivot_z))

    ra_angles = sample_angles(parameters["ra_range_deg"], parameters["sample_step_deg"])
    dec_angles = sample_angles(parameters["dec_range_deg"], parameters["sample_step_deg"])
    fixed_shapes = (("base", base), ("pier", pier))
    closest_by_part = {name: (math.inf, name, "", 0.0, 0.0) for name in ("head", "counterweight")}
    for ra in ra_angles:
        placed_weight = orient(weight, ra)
        for fixed_name, fixed in fixed_shapes:
            candidate = (placed_weight.distance_to(fixed), "counterweight", fixed_name, ra, dec_angles[0])
            closest_by_part["counterweight"] = min(closest_by_part["counterweight"], candidate)
        for dec in dec_angles:
            placed_head = orient(head.rotate(Axis.X, dec), ra)
            for fixed_name, fixed in fixed_shapes:
                candidate = (placed_head.distance_to(fixed), "head", fixed_name, ra, dec)
                closest_by_part["head"] = min(closest_by_part["head"], candidate)

    clearance, moving_name, fixed_name, ra, dec = min(closest_by_part.values())
    displacement = part_motion_bounds(head_size, head_offset, parameters["counterweight_mm"], ra_angles, dec_angles)
    # Distance to a stationary solid decreases by at most the body's travel.
    # Reserve one reported increment and round the bound down for reporting.
    tightest_bound, limiting_part = min(
        (sample[0] - displacement[name], name) for name, sample in closest_by_part.items()
    )
    lower_bound = max(0.0, tightest_bound - REPORT_RESOLUTION_MM)
    reported_bound = math.floor(lower_bound / REPORT_RESOLUTION_MM) * REPORT_RESOLUTION_MM

    if step_path:
        shapes = [base, pier, orient(head.rotate(Axis.X, dec), ra), orient(weight, ra)]
        for shape, label in zip(shapes, ("Base", "Pier", "Head envelope", "Counterweight envelope")):
            shape.label = label
        if not export_step(Compound(children=shapes), step_path):
            raise OSError("STEP export failed")
        if len(import_step(step_path).solids()) != len(shapes):
            raise OSError("STEP readback did not contain the four envelope solids")

    return {
        "pose_count": len(ra_angles) * len(dec_angles),
        "clearance_mm": round(clearance, 3),
        "minimum_clearance_mm": minimum,
        "closest_pair": [moving_name, fixed_name],
        "pose_deg": {"ra": ra, "dec": dec},
        "clearance_pass": clearance >= minimum,
        "continuous_clearance_lower_bound_mm": round(reported_bound, 3),
        "continuous_clearance_limiting_part": limiting_part,
        "continuous_clearance_pass": reported_bound >= minimum,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("parameters", type=Path)
    parser.add_argument("--step", type=Path, help="Write the four solids at the closest sampled pose")
    args = parser.parse_args()
    result = check_envelope(json.loads(args.parameters.read_text()), args.step)
    print(json.dumps(result, indent=2))
    if not result["clearance_pass"]:
        return 1
    return 0 if result["continuous_clearance_pass"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
