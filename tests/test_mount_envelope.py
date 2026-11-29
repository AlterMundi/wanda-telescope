from importlib.util import find_spec
import json
from math import hypot, pi
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import SkipTest, TestCase


if find_spec("build123d") is None:
    raise SkipTest("requires the optional CAD environment")

from build123d import import_step
from mount.envelope import box_envelope, check_envelope


PARAMETERS = Path(__file__).resolve().parents[1] / "mount" / "envelope-example.json"
CABLE_TRIAL = PARAMETERS.with_name("envelope-clearance-example.json")
COUNTERWEIGHT_TRIAL = PARAMETERS.with_name("envelope-counterweight-example.json")


def pair_result(result, first, second):
    return next(item for item in result["pair_results"] if item["pair"] == [first, second])


class MountEnvelopeTests(TestCase):
    def test_nominal_model_retains_clearance_between_grid_poses(self):
        parameters = json.loads(PARAMETERS.read_text())
        result = check_envelope(parameters)
        self.assertEqual(result["pose_count"], 399)
        self.assertTrue(result["clearance_pass"])
        self.assertTrue(result["continuous_clearance_pass"])
        self.assertGreater(result["continuous_clearance_lower_bound_mm"], parameters["minimum_clearance_mm"])
        self.assertLess(result["continuous_clearance_lower_bound_mm"], result["clearance_mm"])
        self.assertEqual(result["continuous_clearance_limiting_part"], "head")

    def test_clear_corners_do_not_hide_an_interference_between_samples(self):
        parameters = {
            **json.loads(PARAMETERS.read_text()),
            "pivot_height_mm": 280,
            "ra_range_deg": [0, 180],
            "dec_range_deg": [-90, -80],
            "sample_step_deg": 180,
        }
        coarse = check_envelope(parameters)
        self.assertEqual(coarse["pose_count"], 4)
        self.assertTrue(coarse["clearance_pass"])
        self.assertFalse(coarse["continuous_clearance_pass"])
        self.assertEqual(coarse["continuous_clearance_lower_bound_mm"], 0)

        finer = check_envelope({**parameters, "sample_step_deg": 10})
        self.assertFalse(finer["clearance_pass"])
        self.assertFalse(finer["continuous_clearance_pass"])
        self.assertAlmostEqual(finer["clearance_mm"], 0)
        self.assertEqual(finer["closest_pair"], ["head", "pier"])

    def test_detects_cable_and_moving_housing_interference_inside_the_dec_range(self):
        parameters = json.loads(CABLE_TRIAL.read_text())
        coarse = check_envelope({**parameters, "sample_step_deg": 180})
        pair = pair_result(coarse, "head-cable", "dec-drive-housing")
        self.assertGreater(pair["sample_clearance_mm"], 10)
        self.assertEqual(pair["continuous_lower_bound_mm"], 0)

        finer = check_envelope(parameters)
        pair = pair_result(finer, "head-cable", "dec-drive-housing")
        self.assertEqual(finer["geometry_provenance"], "simulated")
        self.assertFalse(finer["clearance_pass"])
        self.assertEqual(pair["sample_clearance_mm"], 0)
        self.assertEqual(pair["pose_deg"]["dec"], 90)

    def test_offset_dec_axis_moves_the_envelope_into_a_carrier_component(self):
        parameters = {
            **json.loads(PARAMETERS.read_bytes()), "ra_range_deg": [-1, 1], "dec_range_deg": [80, 100],
            "additional_envelopes": [
                {"id": "camera-cable", "attachment": "dec", "size_mm": [2, 2, 2], "center_mm": [170, 40, 0]},
                {"id": "drive-cover", "attachment": "ra", "size_mm": [2, 2, 2], "center_mm": [170, 20, 20]},
            ],
            "additional_pairs": [["camera-cable", "drive-cover"]],
        }
        centered = check_envelope(parameters)
        self.assertGreater(pair_result(centered, "camera-cable", "drive-cover")["continuous_lower_bound_mm"], 10)
        with TemporaryDirectory() as directory:
            step = Path(directory) / "offset.step"
            offset = check_envelope({**parameters, "dec_axis_offset_yz_mm": [20, 0]}, step)
            self.assertTrue(all(solid.is_valid and solid.volume > 0 for solid in import_step(step).solids()))
        pair = pair_result(offset, "camera-cable", "drive-cover")
        self.assertEqual(offset["dec_axis_offset_yz_mm"], [20, 0])
        self.assertEqual(pair["sample_clearance_mm"], 0)
        self.assertEqual(pair["pose_deg"]["dec"], 90)
        self.assertFalse(offset["continuous_clearance_pass"])

    def test_ra_radius_contains_rotated_declination_boxes_with_nonzero_offset(self):
        part = box_envelope([6, 6, 4], [3, 21, 9], "dec", [20, 8])
        for angle in range(0, 360, 15):
            for vertex in part.home_in_carrier(angle).vertices():
                self.assertLessEqual(hypot(vertex.X, vertex.Y), part.ra_radius + 1e-9)

    def test_ra_motion_cancels_in_relative_clearance_and_step_retains_all_envelopes(self):
        parameters = json.loads(CABLE_TRIAL.read_text())
        parameters["dec_range_deg"] = [-10, 10]
        parameters["sample_step_deg"] = 10
        first = check_envelope(parameters)
        with TemporaryDirectory() as directory:
            step = Path(directory) / "clearance.step"
            second = check_envelope({**parameters, "ra_range_deg": [-30, 70]}, step)
            solids = import_step(step).solids()
            self.assertEqual(len(solids), 7)
            self.assertTrue(all(solid.volume > 0 for solid in solids))
        a = pair_result(first, "head-cable", "dec-drive-housing")
        b = pair_result(second, "head-cable", "dec-drive-housing")
        self.assertEqual(a["sample_clearance_mm"], b["sample_clearance_mm"])
        self.assertEqual(a["continuous_lower_bound_mm"], b["continuous_lower_bound_mm"])
        self.assertGreater(a["continuous_lower_bound_mm"], 10)

    def test_rejects_an_added_component_with_no_clearance_pair(self):
        parameters = {**json.loads(CABLE_TRIAL.read_text()), "additional_pairs": [["head-cable", "pier"]]}
        with self.assertRaisesRegex(ValueError, "needs an explicit clearance pair"):
            check_envelope(parameters)

    def test_rejects_incomplete_or_negative_geometry_uncertainty(self):
        parameters = json.loads(PARAMETERS.read_bytes())
        for allowances in ({"head": 1}, {"head": -1, "base": 0, "pier": 0, "counterweight": 0}):
            with self.subTest(allowances=allowances):
                with self.assertRaisesRegex(ValueError, "geometry uncertainty in millimetres for every envelope part"):
                    check_envelope({**parameters, "geometry_uncertainty_mm": allowances})

    def test_uncertainty_accounts_for_closer_positions_with_the_same_motion(self):
        parameters = json.loads(PARAMETERS.read_bytes())
        parameters.update(ra_range_deg=[-1, 1], dec_range_deg=[-1, 1], sample_step_deg=1)
        parameters["additional_envelopes"] = [
            {"id": "clamp", "attachment": "ra", "size_mm": [6, 6, 6], "center_mm": [164, 0, 0]},
            {"id": "cable-loop", "attachment": "ra", "size_mm": [6, 6, 6], "center_mm": [184, 0, 0]},
        ]
        parameters["additional_pairs"] = [["clamp", "cable-loop"]]
        nominal = check_envelope(parameters)
        self.assertTrue(nominal["continuous_clearance_pass"])
        self.assertAlmostEqual(pair_result(nominal, "clamp", "cable-loop")["sample_clearance_mm"], 14)

        allowances = {"head": 0, "base": 0, "pier": 0, "counterweight": 0, "clamp": 2, "cable-loop": 3}
        adjusted = check_envelope({**parameters, "geometry_uncertainty_mm": allowances})
        self.assertTrue(adjusted["clearance_pass"])
        self.assertFalse(adjusted["continuous_clearance_pass"])
        self.assertEqual(adjusted["continuous_clearance_limiting_pair"], ["clamp", "cable-loop"])
        self.assertEqual(adjusted["geometry_uncertainty_mm"], allowances)
        pair = pair_result(adjusted, "clamp", "cable-loop")
        self.assertEqual(pair["geometry_uncertainty_mm"], 5)
        self.assertEqual(pair["continuous_lower_bound_mm"], pair["sample_lower_bound_mm"])

        parameters["additional_envelopes"][0]["center_mm"][0] += 2
        parameters["additional_envelopes"][1]["center_mm"][0] -= 3
        exact = check_envelope(parameters)
        actual = pair_result(exact, "clamp", "cable-loop")["sample_clearance_mm"]
        self.assertAlmostEqual(actual, 9)
        self.assertLessEqual(pair["continuous_lower_bound_mm"], actual)

    def test_exports_a_checked_shaft_and_the_full_counterweight_adjustment_to_step(self):
        parameters = json.loads(COUNTERWEIGHT_TRIAL.read_bytes())
        with TemporaryDirectory() as directory:
            step = Path(directory) / "adjustment.step"
            report = check_envelope(parameters, step)
            assembly = import_step(step)
            solids = assembly.solids()
            self.assertEqual(len(solids), 5)
            self.assertTrue(all(solid.is_valid and solid.volume > 0 for solid in solids))
            volumes = sorted(solid.volume for solid in solids)
            self.assertAlmostEqual(volumes[0], pi * 6**2 * 120, places=4)
            self.assertAlmostEqual(volumes[1], pi * 24**2 * 83, places=4)
        self.assertTrue(report["continuous_clearance_pass"])
        self.assertEqual(report["counterweight_adjustment"]["occupied_arm_span_mm"], [64.5, 147.5])
        self.assertEqual(report["counterweight_adjustment"]["nominal_center_mm"], 105)
        self.assertGreater(pair_result(report, "head", "counterweight-shaft")["continuous_lower_bound_mm"], 10)

    def test_cleared_nominal_weight_hides_interference_at_the_outer_adjustment(self):
        parameters = json.loads(COUNTERWEIGHT_TRIAL.read_bytes())
        parameters.update(ra_range_deg=[-1, 1], dec_range_deg=[-1, 1], sample_step_deg=0.5)
        parameters["additional_envelopes"] = [
            {"id": "fixture-wall", "attachment": "world", "size_mm": [6, 6, 6], "center_mm": [-141, 23, 390]},
        ]
        parameters["additional_pairs"] = [["counterweight", "fixture-wall"]]
        nominal = {key: value for key, value in parameters.items() if key != "counterweight_adjustment"}
        self.assertTrue(check_envelope(nominal)["continuous_clearance_pass"])

        parameters["additional_pairs"].append(["counterweight-shaft", "fixture-wall"])
        adjusted = check_envelope(parameters)
        self.assertFalse(adjusted["continuous_clearance_pass"])
        self.assertEqual(pair_result(adjusted, "counterweight", "fixture-wall")["sample_clearance_mm"], 0)
        self.assertGreater(pair_result(adjusted, "counterweight-shaft", "fixture-wall")["continuous_lower_bound_mm"], 10)

        parameters["additional_envelopes"][0]["center_mm"] = [-157, 0, 390]
        shaft_only = check_envelope(parameters)
        self.assertEqual(pair_result(shaft_only, "counterweight-shaft", "fixture-wall")["sample_clearance_mm"], 0)
        self.assertGreater(pair_result(shaft_only, "counterweight", "fixture-wall")["sample_clearance_mm"], 0)

    def test_rejects_adjustment_that_cannot_contain_the_installed_weight(self):
        parameters = json.loads(COUNTERWEIGHT_TRIAL.read_bytes())
        with self.assertRaisesRegex(ValueError, "nominal counterweight center"):
            check_envelope({**parameters, "counterweight_mm": [24, 35, 75]})
        with self.assertRaisesRegex(ValueError, "full counterweight must stay within the shaft"):
            check_envelope({**parameters, "counterweight_mm": [24, 65, 105]})
