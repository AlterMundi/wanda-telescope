from importlib.util import find_spec
import json
from pathlib import Path
from unittest import SkipTest, TestCase


if find_spec("build123d") is None:
    raise SkipTest("requires the optional CAD environment")

from mount.envelope import check_envelope


PARAMETERS = Path(__file__).resolve().parents[1] / "mount" / "envelope-example.json"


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
