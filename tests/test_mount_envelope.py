from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import SkipTest, TestCase


if find_spec("build123d") is None:
    raise SkipTest("requires the optional CAD environment")

from build123d import import_step
from mount.envelope import check_envelope


PARAMETERS = Path(__file__).resolve().parents[1] / "mount" / "envelope-example.json"
CABLE_TRIAL = PARAMETERS.with_name("envelope-clearance-example.json")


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
