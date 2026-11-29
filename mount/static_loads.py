"""Bound static axis loads for the existing WANDA equatorial clearance model."""

import argparse
from hashlib import sha256
import json
import math
from pathlib import Path
from typing import NamedTuple

from mount.axis_geometry import dec_axis_offset_yz_mm


GRAVITY_M_S2 = 9.80665


class BodyLoad(NamedTuple):
    mass_kg: float
    mass_error_kg: float
    moment_kg_m: list[float]
    moment_error_kg_m: float


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def nonnegative(item, key, *, positive=False):
    value = item[key]
    if not finite(value) or value < 0 or (positive and value == 0):
        raise ValueError(f"Invalid {key}")
    return value


def angle_range(values):
    if (
        not isinstance(values, list) or len(values) != 2 or not all(map(finite, values))
        or not -360 <= values[0] < values[1] <= 360
    ):
        raise ValueError("Use increasing mechanical axis limits within one turn of home")
    return values


def extrema_sinusoid(cos_coefficient, sin_coefficient, angle_bounds):
    """Return (value, angle) extrema of a cos(θ) + b sin(θ) on a closed interval."""
    lower, upper = angle_bounds
    phase = math.degrees(math.atan2(sin_coefficient, cos_coefficient))
    candidates = [lower, upper]
    candidates.extend(phase + 180 * n for n in range(
        math.ceil((lower - phase) / 180), math.floor((upper - phase) / 180) + 1,
    ))
    values = [(
        cos_coefficient * math.cos(math.radians(angle)) + sin_coefficient * math.sin(math.radians(angle)), angle,
    ) for angle in candidates]
    return min(values), max(values)


def mass_and_first_moment(item, center_mm, *, axis_offset_yz_mm=(0, 0)):
    mass = nonnegative(item, "mass_kg", positive=True)
    error_mass = nonnegative(item, "mass_uncertainty_kg")
    error_center = nonnegative(item, "center_uncertainty_mm") / 1000
    if error_mass >= mass:
        raise ValueError("The mass uncertainty must be smaller than the measured or assumed mass")
    if not isinstance(center_mm, list) or len(center_mm) != 3 or not all(map(finite, center_mm)):
        raise ValueError("Select a three-coordinate center of mass in millimeters")
    x, y, z = center_mm
    offset_y, offset_z = axis_offset_yz_mm
    center = [x / 1000, (y - offset_y) / 1000, (z - offset_z) / 1000]
    # Bound the error of m*r using the triangle inequality and a positional radius.
    uncertainty = error_mass * math.hypot(*center) + (mass + error_mass) * error_center
    return BodyLoad(mass, error_mass, [mass * value for value in center], uncertainty)


def gravity_ranges(ra_bounds, dec_bounds, pole_elevation, carrier, head):
    cosine = math.cos(math.radians(pole_elevation))
    sine = math.sin(math.radians(pole_elevation))
    g_plane, g_polar = GRAVITY_M_S2 * cosine, GRAVITY_M_S2 * sine
    ra_x, ra_y, _ = carrier
    dec_x, dec_y, dec_z = head

    # Rotation about local DEC X leaves the head's X moment unchanged.
    # For each RA, its torque is affine in the rotated Y moment of the head.
    ra_extrema = []
    for rotated_y, dec_deg in extrema_sinusoid(dec_y, -dec_z, dec_bounds):
        for torque, ra_deg in extrema_sinusoid(g_plane * (ra_x + dec_x), -g_plane * (ra_y + rotated_y), ra_bounds):
            ra_extrema.append((torque, ra_deg, dec_deg))

    # DEC gravity torque is affine in cos(RA) at each DEC angle.
    # Use the extrema of cos(RA), then find the DEC extrema for each.
    dec_extrema = []
    for cosine_ra, ra_deg in extrema_sinusoid(1, 0, ra_bounds):
        cos_coefficient = -g_polar * dec_y - g_plane * cosine_ra * dec_z
        sin_coefficient = g_polar * dec_z - g_plane * cosine_ra * dec_y
        for torque, dec_deg in extrema_sinusoid(cos_coefficient, sin_coefficient, dec_bounds):
            dec_extrema.append((torque, ra_deg, dec_deg))
    return (min(ra_extrema), max(ra_extrema)), (min(dec_extrema), max(dec_extrema))


def summarize_axis(extrema, uncertainty_nm, other_nm):
    peak, ra_deg, dec_deg = max(extrema, key=lambda item: abs(item[0]))
    return {
        "nominal_gravity_range_nm": [extrema[0][0], extrema[1][0]],
        "nominal_peak_gravity_torque_nm": abs(peak),
        "nominal_peak_gravity_torque_signed_nm": peak,
        "nominal_peak_pose_deg": {"ra": ra_deg, "dec": dec_deg},
        "mass_and_center_uncertainty_bound_nm": uncertainty_nm,
        "additional_static_torque_bound_nm": other_nm,
        "static_torque_upper_bound_nm": abs(peak) + uncertainty_nm + other_nm,
    }


def check_static_loads(envelope, trial):
    ra_bounds, dec_bounds = (angle_range(envelope[key]) for key in ("ra_range_deg", "dec_range_deg"))
    dec_offset = dec_axis_offset_yz_mm(envelope)
    elevation = envelope["pole_elevation_deg"]
    if not finite(elevation) or not 0 < elevation < 90:
        raise ValueError("Pole elevation must be between 0 and 90 degrees")
    _, _, arm_mm = envelope["counterweight_mm"]
    if not finite(arm_mm) or arm_mm <= 0:
        raise ValueError("Use a positive counterweight arm from the clearance model")
    if trial["provenance"] not in ("simulated", "measured"):
        raise ValueError("Select simulated or measured load inputs")
    components = trial["components"]
    if not isinstance(components, list) or not components or not all(isinstance(item, dict) for item in components):
        raise ValueError("Select the mass and center of each moving component")
    if not any(item.get("moves_with") == "dec" for item in components):
        raise ValueError("Include at least one component that moves with DEC")

    ballast = mass_and_first_moment(trial["counterweight"], [-arm_mm, 0, 0])
    by_motion = {"ra": [], "dec": []}
    names = set()
    for item in components:
        name, moves_with = item["id"], item["moves_with"]
        if not isinstance(name, str) or not name.strip() or name in names or moves_with not in ("ra", "dec"):
            raise ValueError("Use stable, unique component IDs and choose ra or dec motion")
        names.add(name)
        offset = dec_offset if moves_with == "dec" else (0, 0)
        by_motion[moves_with].append(mass_and_first_moment(item, item["center_of_mass_mm"], axis_offset_yz_mm=offset))

    carrier_components = [ballast, *by_motion["ra"]]
    head_components = by_motion["dec"]
    carrier = [math.fsum(body.moment_kg_m[i] for body in carrier_components) for i in range(3)]
    head = [math.fsum(body.moment_kg_m[i] for body in head_components) for i in range(3)]
    head_mass = math.fsum(body.mass_kg for body in head_components)
    # The translated DEC pivot is fixed in the RA carrier. Only the lever from that pivot rotates with DEC.
    carrier[1] += head_mass * dec_offset[0] / 1000
    carrier[2] += head_mass * dec_offset[1] / 1000
    ra_range, dec_range = gravity_ranges(ra_bounds, dec_bounds, elevation, carrier, head)

    all_components = carrier_components + head_components
    dec_error = math.fsum(body.moment_error_kg_m for body in head_components)
    offset_moment_error = math.fsum(body.mass_error_kg for body in head_components) * math.hypot(*dec_offset) / 1000
    ra_error = math.fsum(body.moment_error_kg_m for body in all_components) + offset_moment_error
    total_mass_upper = math.fsum(body.mass_kg + body.mass_error_kg for body in all_components)
    dec_mass_upper = math.fsum(body.mass_kg + body.mass_error_kg for body in head_components)
    full_gravity = total_mass_upper * GRAVITY_M_S2
    pole = math.radians(elevation)
    extra = trial["additional_axis_torque_bound_nm"]
    lateral_moment_without_ballast = math.fsum(body.moment_kg_m[0] for body in all_components[1:])

    return {
        "schema": "wanda.mount-static-loads/v1", "input_provenance": trial["provenance"],
        "pole_elevation_deg": elevation, "ra_range_deg": ra_bounds, "dec_range_deg": dec_bounds,
        **({"dec_axis_offset_yz_mm": dec_offset} if "dec_axis_offset_yz_mm" in envelope else {}),
        "ra": {
            **summarize_axis(ra_range, ra_error * GRAVITY_M_S2 * math.cos(pole), nonnegative(extra, "ra")),
            "axial_weight_force_upper_n": full_gravity * math.sin(pole),
            "radial_weight_force_upper_n": full_gravity * math.cos(pole),
        },
        "dec": {
            **summarize_axis(dec_range, dec_error * GRAVITY_M_S2, nonnegative(extra, "dec")),
            "total_weight_force_upper_n": dec_mass_upper * GRAVITY_M_S2,
        },
        "counterweight": {
            "configured_arm_mm": arm_mm,
            "ideal_arm_mm_for_nominal_x_balance": 1000 * lateral_moment_without_ballast / ballast.mass_kg,
        },
    }


def static_load_report(envelope_bytes, trial_bytes, travel_bytes=None):
    envelope, trial = map(json.loads, (envelope_bytes, trial_bytes))
    geometry_digest = sha256(envelope_bytes).hexdigest()
    binding = {}
    if travel_bytes is not None:
        travel = json.loads(travel_bytes)
        assembly = trial["assembly_id"]
        if (
            travel["schema"] != "wanda.mount-travel-screen/v1"
            or travel["envelope_sha256"] != geometry_digest
            or travel.get("dec_axis_offset_yz_mm") != envelope.get("dec_axis_offset_yz_mm")
            or travel["continuous_clearance_pass"] is not True
            or not isinstance(travel["candidate_ranges_deg"], dict)
            or travel["input_provenance"] != trial["provenance"]
            or not isinstance(assembly, str) or not assembly.strip() or travel["assembly_id"] != assembly
        ):
            raise ValueError("Select passing travel for the exact geometry, assembly and load provenance")
        for key in ("ra_range_deg", "dec_range_deg"):
            lower, upper = angle_range(travel["candidate_ranges_deg"][key])
            outer_lower, outer_upper = angle_range(envelope[key])
            if not outer_lower <= lower < 0 < upper <= outer_upper:
                raise ValueError("The selected travel must enclose home inside the geometry ranges")
            envelope[key] = [lower, upper]
        binding = {"assembly_id": assembly, "travel_report_sha256": sha256(travel_bytes).hexdigest()}
    return {
        **check_static_loads(envelope, trial), **binding,
        "envelope_sha256": geometry_digest, "load_trial_sha256": sha256(trial_bytes).hexdigest(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("envelope", type=Path, help="WANDA clearance configuration JSON")
    parser.add_argument("trial", type=Path, help="Mass, center-of-mass and disturbance bounds JSON")
    parser.add_argument("--travel-report", type=Path, help="Restrict the load screen to the selected bench travel")
    args = parser.parse_args()
    try:
        travel = args.travel_report.read_bytes() if args.travel_report else None
        report = static_load_report(args.envelope.read_bytes(), args.trial.read_bytes(), travel)
        output = json.dumps(report, indent=2, allow_nan=False)
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as error:
        parser.exit(1, f"{error}\n")
    print(output)


if __name__ == "__main__":
    main()
