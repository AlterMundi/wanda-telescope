"""Bound clearance over a German equatorial mount envelope and optionally export STEP."""
import argparse
from dataclasses import dataclass
from hashlib import sha256
import json
import math
from pathlib import Path
import re

from build123d import Align, Axis, Box, Compound, Cylinder, Shape, export_step, import_step

from mount.axis_geometry import dec_axis_offset_yz_mm


REPORT_RESOLUTION_MM = 0.001
PART_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}")
BASE_PAIRS = (("head", "base"), ("head", "pier"), ("counterweight", "base"), ("counterweight", "pier"))
ADJUSTMENT_PAIRS = (
    ("counterweight-shaft", "base"), ("counterweight-shaft", "pier"),
    ("head", "counterweight"), ("head", "counterweight-shaft"),
)


@dataclass(frozen=True)
class EnvelopePart:
    solid: Shape
    attachment: str
    ra_radius: float = 0
    dec_radius: float = 0
    dec_axis: Axis | None = None

    def home_in_carrier(self, dec):
        return self.solid if self.dec_axis is None else self.solid.rotate(self.dec_axis, dec)


def sample_angles(bounds, max_step):
    start, stop = bounds
    if not all(map(math.isfinite, (start, stop, max_step))) or start >= stop or max_step <= 0:
        raise ValueError("Axis limits must be finite and increasing and the sampling step positive")
    count = math.ceil((stop - start) / max_step)
    return [start + (stop - start) * index / count for index in range(count + 1)]


def half_grid_step_radians(angles):
    return math.radians(max(end - start for start, end in zip(angles, angles[1:])) / 2)


def box_envelope(size, center, attachment, dec_offset):
    if not all(isinstance(vector, (list, tuple)) and len(vector) == 3 for vector in (size, center)) or not all(
        type(value) in (int, float) and math.isfinite(value) for value in (*size, *center)
    ) or not all(value > 0 for value in size):
        raise ValueError("Envelope boxes need positive XYZ sizes and a finite XYZ center")
    solid = Box(*size).translate(tuple(center))
    if attachment == "world":
        return EnvelopePart(solid, attachment)
    x = abs(center[0]) + size[0] / 2
    if attachment == "ra":
        return EnvelopePart(solid, attachment, math.hypot(x, abs(center[1]) + size[1] / 2))
    y, z = dec_offset
    dec_radius = math.hypot(abs(center[1] - y) + size[1] / 2, abs(center[2] - z) + size[2] / 2)
    # The DEC pivot remains offset in the carrier as the body sweeps around it.
    ra_radius = math.hypot(x, abs(y) + dec_radius)
    return EnvelopePart(solid, attachment, ra_radius, dec_radius, Axis((0, y, z), (1, 0, 0)))


def counterweight_envelope(radius, arm_span):
    inner, outer = arm_span
    center = -(inner + outer) / 2
    solid = Cylinder(radius, outer - inner).rotate(Axis.Y, 90).translate((center, 0, 0))
    return EnvelopePart(solid, "ra", math.hypot(max(abs(inner), abs(outer)), radius))


def counterweight_parts(parameters):
    radius, length, nominal = parameters["counterweight_mm"]
    half_length = length / 2
    adjustment = parameters.get("counterweight_adjustment")
    if adjustment is None:
        return {"counterweight": counterweight_envelope(radius, (nominal - half_length, nominal + half_length))}, None
    if not isinstance(adjustment, dict) or set(adjustment) != {"center_range_mm", "shaft_radius_mm", "shaft_span_mm"}:
        raise ValueError("Select the counterweight center range, shaft radius and shaft span")
    center_range, shaft_span = adjustment["center_range_mm"], adjustment["shaft_span_mm"]
    for span in (center_range, shaft_span):
        if (not isinstance(span, list) or len(span) != 2
                or not all(type(value) in (int, float) and math.isfinite(value) for value in span)
                or not 0 < span[0] < span[1]):
            raise ValueError("Counterweight and shaft ranges must increase away from the carrier origin")
    shaft_radius = adjustment["shaft_radius_mm"]
    if type(shaft_radius) not in (int, float) or not math.isfinite(shaft_radius) or not 0 < shaft_radius < radius:
        raise ValueError("The shaft radius must be positive and smaller than the counterweight radius")
    if not center_range[0] <= nominal <= center_range[1]:
        raise ValueError("The nominal counterweight center must stay within the selected adjustment range")
    occupied = [center_range[0] - half_length, center_range[1] + half_length]
    if not shaft_span[0] <= occupied[0] < occupied[1] <= shaft_span[1]:
        raise ValueError("The full counterweight must stay within the shaft at both adjustment endpoints")
    return {
        "counterweight": counterweight_envelope(radius, occupied),
        "counterweight-shaft": counterweight_envelope(shaft_radius, shaft_span),
    }, {**adjustment, "nominal_center_mm": nominal, "occupied_arm_span_mm": occupied}


def add_envelopes(parts, parameters, base_pairs, dec_offset):
    extra = parameters.get("additional_envelopes", [])
    extra_pairs = parameters.get("additional_pairs", [])
    if not isinstance(extra, list) or not isinstance(extra_pairs, list):
        raise ValueError("Specify additional_envelopes and additional_pairs as arrays")
    added = set()
    for item in extra:
        if not isinstance(item, dict):
            raise ValueError("Each additional envelope must be an object")
        name, attachment = item.get("id"), item.get("attachment")
        if not isinstance(name, str) or not PART_ID.fullmatch(name) or name in parts:
            raise ValueError("Select unique component IDs for additional envelopes")
        if attachment not in ("world", "ra", "dec"):
            raise ValueError("Each envelope must attach to world, ra or dec")
        parts[name] = box_envelope(item["size_mm"], item["center_mm"], attachment, dec_offset)
        added.add(name)

    pairs = list(base_pairs)
    seen = {frozenset(pair) for pair in pairs}
    checked = set()
    for pair in extra_pairs:
        if (not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(name, str) and name in parts for name in pair)
                or pair[0] == pair[1] or frozenset(pair) in seen):
            raise ValueError("Additional clearance pairs must be distinct pairs of known components")
        pairs.append(tuple(pair))
        seen.add(frozenset(pair))
        checked.update(pair)
    if added - checked:
        raise ValueError("Each additional envelope needs an explicit clearance pair")
    return pairs


def solid_clearance(first, second):
    distance = first.distance_to(second)
    if distance == 0:
        return 0.0
    a, b = first.bounding_box(), second.bounding_box()
    if all(max(a0, b0) < min(a1, b1) for a0, a1, b0, b1 in zip(a.min, a.max, b.min, b.max)):
        # A solid fully inside another has a positive kernel boundary distance.
        overlap = first.intersect(second)
        if overlap and any(shape.volume > 0 for shape in overlap):
            return 0.0
    return distance


def sweep_pair(names, parts, orient, ra_angles, dec_angles):
    first, second = (parts[name] for name in names)
    if first.attachment == second.attachment:
        distance = solid_clearance(first.solid, second.solid)
        return distance, (ra_angles[0], dec_angles[0]), 0.0

    if first.attachment != "world" and second.attachment != "world":
        # Remove the common RA and pole tilt. Only DEC changes the separation.
        distance, dec = min(
            (solid_clearance(first.home_in_carrier(dec), second.home_in_carrier(dec)), dec) for dec in dec_angles
        )
        travel = half_grid_step_radians(dec_angles) * (first.dec_radius + second.dec_radius)
        return distance, (ra_angles[0], dec), travel

    fixed, moving = (first, second) if first.attachment == "world" else (second, first)
    dec_samples = dec_angles if moving.attachment == "dec" else dec_angles[:1]
    distance, ra, dec = min(
        (solid_clearance(fixed.solid, orient(moving.home_in_carrier(dec), ra)), ra, dec)
        for ra in ra_angles for dec in dec_samples
    )
    travel = half_grid_step_radians(ra_angles) * moving.ra_radius + half_grid_step_radians(dec_angles) * moving.dec_radius
    return distance, (ra, dec), travel


def round_lower_bound(value):
    # Reserve an increment before rounding downward.
    return round(math.floor(max(0.0, value - REPORT_RESOLUTION_MM) / REPORT_RESOLUTION_MM) * REPORT_RESOLUTION_MM, 3)


def clearance_allowances(parameters, parts, pairs):
    if "geometry_uncertainty_mm" not in parameters:
        return {pair: 0 for pair in pairs}
    uncertainty = parameters["geometry_uncertainty_mm"]
    if (not isinstance(uncertainty, dict) or set(uncertainty) != set(parts)
            or any(type(value) not in (int, float) or not math.isfinite(value) or value < 0
                   for value in uncertainty.values())):
        raise ValueError("Select a finite nonnegative geometry uncertainty in millimetres for every envelope part")
    allowances = {pair: sum(uncertainty[name] for name in pair) for pair in pairs}
    if not all(map(math.isfinite, allowances.values())):
        raise ValueError("Combined geometry uncertainty must remain finite")
    return allowances


def check_envelope(parameters, step_path=None):
    provenance = parameters.get("geometry_provenance", "unspecified")
    if provenance not in ("simulated", "measured", "unspecified"):
        raise ValueError("Select simulated or measured envelope geometry when known")
    tilt = parameters["pole_elevation_deg"]
    if not 0 < tilt < 90:
        raise ValueError("Pole elevation must be between 0 and 90 degrees")
    dec_offset = dec_axis_offset_yz_mm(parameters)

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
    weight_parts, adjustment = counterweight_parts(parameters)
    parts = {
        "base": EnvelopePart(base, "world"),
        "pier": EnvelopePart(pier, "world"),
        "head": box_envelope(head_size, (head_offset, 0, 0), "dec", dec_offset),
        **weight_parts,
    }
    pairs = add_envelopes(parts, parameters, BASE_PAIRS + (ADJUSTMENT_PAIRS if adjustment is not None else ()), dec_offset)
    allowances = clearance_allowances(parameters, parts, pairs)

    def orient(shape, ra):
        return shape.rotate(Axis.Z, ra).rotate(Axis.X, tilt - 90).translate((0, 0, pivot_z))

    ra_angles = sample_angles(parameters["ra_range_deg"], parameters["sample_step_deg"])
    dec_angles = sample_angles(parameters["dec_range_deg"], parameters["sample_step_deg"])
    results = {pair: sweep_pair(pair, parts, orient, ra_angles, dec_angles) for pair in pairs}
    clearance, closest_pair, (ra, dec) = min((distance, pair, pose) for pair, (distance, pose, _) in results.items())
    bounds = {pair: distance - travel - allowances[pair] for pair, (distance, _, travel) in results.items()}
    tightest_bound, limiting_pair = min((bound, pair) for pair, bound in bounds.items())
    reported_bound = round_lower_bound(tightest_bound)

    if step_path:
        labels = {
            "base": "Base", "pier": "Pier", "head": "Head envelope", "counterweight": "Counterweight envelope",
            "counterweight-shaft": "Counterweight shaft envelope",
        }
        if adjustment is not None:
            labels["counterweight"] = "Counterweight adjustment envelope"
        shapes = []
        for name, part in parts.items():
            shape = part.solid if part.attachment == "world" else orient(part.home_in_carrier(dec), ra)
            shape.label = labels.get(name, name)
            shapes.append(shape)
        if not export_step(Compound(children=shapes), step_path):
            raise OSError("STEP export failed")
        if len(import_step(step_path).solids()) != len(shapes):
            raise OSError("STEP readback did not contain the selected envelope solids")

    return {
        "geometry_provenance": provenance,
        "pose_count": len(ra_angles) * len(dec_angles),
        "clearance_mm": round(clearance, 3),
        "minimum_clearance_mm": minimum,
        "closest_pair": list(closest_pair),
        "pose_deg": {"ra": ra, "dec": dec},
        "clearance_pass": clearance >= minimum,
        "continuous_clearance_lower_bound_mm": reported_bound,
        "continuous_clearance_limiting_part": limiting_pair[0],
        "continuous_clearance_limiting_pair": list(limiting_pair),
        "continuous_clearance_pass": reported_bound >= minimum,
        **({"dec_axis_offset_yz_mm": dec_offset} if "dec_axis_offset_yz_mm" in parameters else {}),
        **({"counterweight_adjustment": adjustment} if adjustment is not None else {}),
        **({"geometry_uncertainty_mm": parameters["geometry_uncertainty_mm"]}
           if "geometry_uncertainty_mm" in parameters else {}),
        "pair_results": [
            {"pair": list(pair), "sample_clearance_mm": round(distance, 3),
             "pose_deg": {"ra": pose[0], "dec": pose[1]},
             "continuous_lower_bound_mm": round_lower_bound(bounds[pair]),
             **({"geometry_uncertainty_mm": allowances[pair],
                 "sample_lower_bound_mm": round_lower_bound(distance - allowances[pair])}
                if "geometry_uncertainty_mm" in parameters else {})}
            for pair, (distance, pose, _) in results.items()
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("parameters", type=Path)
    parser.add_argument("--step", type=Path, help="Write the envelope solids at the closest sampled pose")
    args = parser.parse_args()
    try:
        configuration = args.parameters.read_bytes()
        result = check_envelope(json.loads(configuration), args.step)
        result["envelope_sha256"] = sha256(configuration).hexdigest()
        output = json.dumps(result, indent=2, allow_nan=False)
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as error:
        parser.exit(1, f"{error}\n")
    print(output)
    if not result["clearance_pass"]:
        return 1
    return 0 if result["continuous_clearance_pass"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
