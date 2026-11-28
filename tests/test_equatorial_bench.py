import json
from pathlib import Path

import pytest

from mount.equatorial_bench import AxisPose, EquatorialBench, HOME, MotionRefused


PARAMETERS = Path(__file__).resolve().parents[1] / "mount" / "envelope-example.json"


def new_mount(sign=1):
    envelope = json.loads(PARAMETERS.read_text())
    return EquatorialBench(envelope["ra_range_deg"], envelope["dec_range_deg"], slew_deg_s=4, ra_tracking_sign=sign)


def test_slew_requires_local_home_and_a_target_inside_both_axis_ranges():
    mount = new_mount()
    assert mount.status()["reference_valid"] is False
    with pytest.raises(MotionRefused):
        mount.slew_to(AxisPose(0, 0))
    with pytest.raises(MotionRefused):
        mount.start_tracking()
    mount.confirm_local_home()
    for bad_pose in (AxisPose(101, 0), AxisPose(0, -91), AxisPose(0, float("nan")), AxisPose(True, 0)):
        with pytest.raises(MotionRefused):
            mount.slew_to(bad_pose)
    assert mount.position == HOME

    mount.slew_to(AxisPose(12, -6))
    mount.advance(1)
    assert mount.position == AxisPose(4, -2)
    assert mount.status()["state"] == "slewing"
    with pytest.raises(MotionRefused):
        mount.confirm_local_home()
    mount.stop()
    mount.advance(300)
    assert mount.status()["state"] == "ready"
    assert mount.position == AxisPose(4, -2)
    mount.slew_to(AxisPose(-8, 6))
    mount.advance(60)
    assert mount.position == AxisPose(-8, 6)


@pytest.mark.parametrize("sign", [1, -1])
def test_sidereal_model_moves_only_ra_and_latches_the_limit_in_either_direction(sign):
    mount = new_mount(sign)
    mount.confirm_local_home()
    mount.slew_to(AxisPose(0, 44))
    mount.advance(12)
    mount.start_tracking()
    mount.advance(60)
    assert mount.position.ra_deg * 3600 == pytest.approx(sign * 15.04107 * 60, abs=0.01)
    assert mount.position.dec_deg == 44
    mount.advance(100_000)
    assert mount.position == AxisPose(sign * 100, 44)
    assert mount.status() == {
        "schema": "wanda.equatorial-bench/v1", "provenance": "simulated", "state": "fault",
        "reference_valid": False, "position": {"ra_deg": sign * 100, "dec_deg": 44}, "fault": "RA_TRAVEL_LIMIT",
    }
    mount.stop()
    assert mount.status()["fault"] == "RA_TRAVEL_LIMIT"


def test_local_recovery_requires_cleared_interlocks_and_a_new_home_after_power_loss():
    mount = new_mount()
    mount.confirm_local_home()
    mount.slew_to(AxisPose(32, 30))
    mount.advance(2)
    mount.trip_fault("DRIVE_POWER_LOSS")
    mount.advance(100)
    assert mount.position == AxisPose(8, 7.5)
    assert not mount.status()["reference_valid"]
    with pytest.raises(MotionRefused):
        mount.confirm_local_home()
    with pytest.raises(MotionRefused):
        mount.acknowledge_local_recovery(power_available=False, limits_clear=True)
    with pytest.raises(MotionRefused):
        mount.acknowledge_local_recovery(power_available=True, limits_clear=False)
    mount.acknowledge_local_recovery(power_available=True, limits_clear=True)
    assert mount.status()["position"] is None
    with pytest.raises(MotionRefused):
        mount.slew_to(AxisPose(1, 1))
    mount.confirm_local_home()
    assert mount.status()["reference_valid"]
    assert mount.position == HOME
