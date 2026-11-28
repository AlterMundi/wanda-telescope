"""Sample a German equatorial mount envelope and optionally export STEP."""
import argparse
import json
import math
from pathlib import Path

from build123d import Align, Axis, Box, Compound, Cylinder, export_step, import_step


def sample_angles(bounds, max_step):
    start, stop = bounds
    if not all(map(math.isfinite, (start, stop, max_step))) or start >= stop or max_step <= 0:
        raise ValueError("Axis limits must be finite and increasing and the sampling step positive")
    count = math.ceil((stop - start) / max_step)
    return [start + (stop - start) * index / count for index in range(count + 1)]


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
    closest = (math.inf, "", "", 0.0, 0.0)
    for ra in ra_angles:
        placed_weight = orient(weight, ra)
        for fixed_name, fixed in fixed_shapes:
            closest = min(closest, (placed_weight.distance_to(fixed), "counterweight", fixed_name, ra, dec_angles[0]))
        for dec in dec_angles:
            placed_head = orient(head.rotate(Axis.X, dec), ra)
            for fixed_name, fixed in fixed_shapes:
                closest = min(closest, (placed_head.distance_to(fixed), "head", fixed_name, ra, dec))

    clearance, moving_name, fixed_name, ra, dec = closest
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
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("parameters", type=Path)
    parser.add_argument("--step", type=Path, help="Write the four solids at the closest sampled pose")
    args = parser.parse_args()
    result = check_envelope(json.loads(args.parameters.read_text()), args.step)
    print(json.dumps(result, indent=2))
    return 0 if result["clearance_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
