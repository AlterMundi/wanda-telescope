from hashlib import sha256
import json
import math
import subprocess
import sys

import numpy as np
import pytest

from camera.pi_still import save_still_evidence
from dev_tools.export_pi_observation import export_pi_observation
from dev_tools.measure_fixed_fov import measure_selection
from utils.observation import manifest_bytes
from utils.observation_files import validate_archive_manifest


NODE = "wanda-fov-test"
SETUP = "fixed-optics-fixture"
SOURCE = {"kind": "simulated", "fixture_id": SETUP}
CENTER = [160, 140]
IMAGING = {
    "sensor_model": "fixture-sensor", "sensor_output_size_px": [800, 700], "sensor_bit_depth": 12,
    "scaler_crop_px": [10, 20, 790, 675], "transform": {"hflip": False, "vflip": False, "transpose": False},
}
OPTICS = {"kind": "physical", "sensor": "fixture-sensor", "lens": "fixture-lens", "clock_source": "fixture-clock", "optics_setup_id": SETUP}


def marked_xy(bearing, radius):
    angle = math.radians(bearing)
    return [CENTER[0] + radius * math.cos(angle), CENTER[1] + radius * math.sin(angle)]


def survey(root, assembly="bare", *, obstructed=None, source=SOURCE, imaging=None):
    rays = []
    jpeg = root / f"{assembly}.jpg"
    pixels = np.full((280, 320, 3), 12, dtype=np.uint8)
    for bearing in range(0, 360, 45):
        clipped = bearing == obstructed
        visible = marked_xy(bearing, 92 if clipped else 110)
        ray = {
            "bearing_deg": bearing, "visible_xy": visible,
            "visible_altitude_deg": 12 if clipped else 0,
            "outside_altitude_deg": 10 if clipped else -2,
        }
        if not clipped:
            ray["horizon_xy"] = visible
        x, y = map(round, visible)
        pixels[y-1:y+2, x-1:x+2] = 240
        rays.append(ray)

    save_still_evidence(jpeg, pixels, {"ExposureTime": 100_000, "AnalogueGain": 1.0}, "2025-01-01T00:00:00Z", {}, imaging=imaging)
    bundle = root / f"{assembly}-frame"
    observation = export_pi_observation(jpeg, bundle, node_id=NODE, source=source)
    return observation, {
        "node_id": NODE, "provenance": source["kind"], "optics_setup_id": SETUP,
        "assembly": assembly, "survey_method": "Scripted surveyed targets", "zenith_xy": CENTER,
        "cross_ray_tolerance_px": 1, "rays": rays,
        "bundle": bundle.name, "manifest_sha256": sha256((bundle / "latest.json").read_bytes()).hexdigest(),
    }


def test_cli_pins_evidence_for_eight_visible_horizon_targets_and_exports_extent(tmp_path):
    observation, selection = survey(tmp_path)
    path = tmp_path / "survey.json"
    path.write_bytes(manifest_bytes(selection))
    process = subprocess.run([sys.executable, "-m", "dev_tools.measure_fixed_fov", str(path)], check=True, text=True, capture_output=True)
    report = json.loads(process.stdout)
    assert report["selection_sha256"] == sha256(path.read_bytes()).hexdigest()
    assert report["manifest_sha256"] == selection["manifest_sha256"]
    assert report["capture_id"] == observation["capture_id"]
    assert report["image_sha256"] == observation["image"]["sha256"]
    assert report["provenance"] == "simulated"
    assert report["horizon"]["all_eight_sampled_positions_visible"] is True
    assert report["horizon"]["largest_gap_between_visible_marks_deg"] == 45
    assert report["horizon"]["radius_range_px"] == pytest.approx([110, 110])
    assert report["horizon"]["min_frame_margin_px"] == 29
    assert report["axes"]["horizontal"] == report["axes"]["vertical"] == {"visible_span_deg": 180, "outside_span_deg": 184}
    exported = export_pi_observation(
        tmp_path / "bare.jpg", tmp_path / "with-fov", node_id=NODE, source={**SOURCE, "field_of_view": report["field_of_view"]},
    )
    assert exported["field_of_view"] == report["field_of_view"]
    assert exported["capture_id"] == report["capture_id"]
    assert exported["image"]["sha256"] == report["image_sha256"]


def test_cover_trial_brackets_clipping_without_extrapolating_visibility(tmp_path):
    _, selection = survey(tmp_path, "enclosed", obstructed=90)
    report = measure_selection(tmp_path, selection)
    assert report["assembly"] == "enclosed"
    assert report["horizon"]["all_eight_sampled_positions_visible"] is False
    assert report["horizon"]["visible_bearings"] == 7
    assert report["axes"]["vertical"] == {"visible_span_deg": 168, "outside_span_deg": 172}
    assert report["field_of_view"]["vertical_deg"] == 168
    assert next(ray for ray in report["rays"] if ray["bearing_deg"] == 90)["horizon"] == "outside_bracket"

    four_rays = [ray for ray in selection["rays"] if ray["bearing_deg"] % 90 == 0]
    four_rays[0] = {key: value for key, value in four_rays[0].items() if key != "horizon_xy"}
    partial = measure_selection(tmp_path, {**selection, "rays": four_rays})
    assert partial["horizon"]["measured_bearings"] == 4
    assert partial["horizon"]["unmeasured_bearings_deg"] == [45, 135, 225, 315]
    assert partial["horizon"]["unrecorded_horizon_bearings_deg"] == [0]
    assert partial["horizon"]["outside_horizon_bearings_deg"] == [90]
    assert partial["horizon"]["largest_gap_between_visible_marks_deg"] == 270
    assert partial["rays"][0]["horizon"] == "unrecorded"


def test_uncertainty_limits_the_exported_visible_span_and_excluded_horizon(tmp_path):
    _, selection = survey(tmp_path, "enclosed", obstructed=90)
    selection["rays"][2].update(visible_altitude_deg=1, outside_altitude_deg=0.1)
    result = measure_selection(tmp_path, {**selection, "altitude_uncertainty_deg": 0.25})
    assert result["axes"]["horizontal"]["visible_span_deg"] == 180
    assert result["field_of_view"]["horizontal_deg"] == 179.5
    assert result["axes"]["vertical"]["outside_span_upper_bound_deg"] == pytest.approx(182.4)
    assert result["horizon"]["outside_horizon_bearings_deg"] == []
    assert result["horizon"]["unrecorded_horizon_bearings_deg"] == [90]
    assert result["horizon"]["largest_gap_between_visible_marks_deg"] == 90


def projection_trial(code, sign, *, directions=None):
    if directions is None:
        directions = [(14, 0), (119, 31), (203, 56), (310, 69), (65, 11), (241, 45)]
    targets = []
    for index, (azimuth, altitude) in enumerate(directions):
        radial = (math.pi / 2 - math.radians(altitude) if code == "ARC"
                  else math.sqrt(2 - 2 * math.sin(math.radians(altitude))))
        targets.append({"id": f"marker-{index}", "role": "fit" if index < 4 else "check",
                        "true_azimuth_deg": azimuth, "altitude_deg": altitude,
                        "xy": marked_xy(37 + sign * azimuth, 80 * radial)})
    return {"projection": code, "max_fit_error_px": 0.5, "max_check_error_px": 0.5, "targets": targets}


@pytest.mark.parametrize(("code", "sign"), [("ARC", 1), ("ZEA", -1)])
def test_fits_true_north_orientation_and_checks_a_pinned_projection(tmp_path, code, sign):
    observation, selection = survey(tmp_path)
    selection["projection_trial"] = projection_trial(code, sign)
    result = measure_selection(tmp_path, selection)
    trial = result["projection_trial"]
    assert result["provenance"] == "simulated" and result["image_sha256"] == observation["image"]["sha256"]
    assert trial["state"] == "checked" and trial["selected_sign"] == sign
    fitted, = [candidate for candidate in trial["candidates"] if candidate["within_error_bounds"]]
    assert fitted["radial_scale_px"] == pytest.approx(80)
    assert fitted["north_image_bearing_deg"] == pytest.approx(37)
    assert fitted["max_error_px"]["check"] < 1e-8
    assert [target["role"] for target in fitted["targets"]].count("check") == 2


def test_projection_trial_keeps_coverage_and_rejects_an_independent_miss(tmp_path):
    _, selection = survey(tmp_path)
    trial = projection_trial("ARC", 1)
    trial["targets"][-1]["xy"][0] += 10
    selection["projection_trial"] = trial
    file = tmp_path / "invalid-model.json"
    file.write_bytes(manifest_bytes(selection))
    result = subprocess.run([sys.executable, "-m", "dev_tools.measure_fixed_fov", str(file)],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 2, result.stderr
    report = json.loads(result.stdout)
    trial = report["projection_trial"]
    assert trial["state"] == "outside_error_bounds" and trial["selected_sign"] is None
    direct = trial["candidates"][0]
    assert direct["max_error_px"]["fit"] < 1e-8 and direct["max_error_px"]["check"] == pytest.approx(10)
    assert report["horizon"]["all_eight_sampled_positions_visible"]


def test_projection_trial_retains_ambiguous_orientation_and_rejects_reused_targets(tmp_path):
    _, selection = survey(tmp_path)
    targets = [(0, 40), (180, 35), (0, 75), (180, 65), (0, 50), (180, 20)]
    selection["projection_trial"] = projection_trial("ZEA", -1, directions=targets)
    trial = measure_selection(tmp_path, selection)["projection_trial"]
    assert trial["state"] == "ambiguous" and trial["selected_sign"] is None
    items = selection["projection_trial"]["targets"]
    items[-1] = {**items[0], "role": "check", "id": "duplicate-fit-pixels"}
    with pytest.raises(ValueError, match="distinct ID, pixel and sky direction"):
        measure_selection(tmp_path, selection)


@pytest.mark.parametrize("state", ["same-pose", "different-pose", "no-pose", "failed-check"])
def test_projection_export_requires_same_fixed_pose_and_passed_check(tmp_path, state):
    source = {**SOURCE, "optics_setup_id": SETUP, "fixed_pose_id": "pose-a"}
    _, selection = survey(tmp_path, source=source, imaging=IMAGING)
    selection["projection_trial"] = projection_trial("ARC", 1)
    if state != "no-pose":
        selection["fixed_pose_id"] = "pose-a"
        with pytest.raises(ValueError, match="fixed camera pose differs"):
            measure_selection(tmp_path, {**selection, "fixed_pose_id": "pose-b"})
    if state == "failed-check":
        selection["projection_trial"]["targets"][-1]["xy"][0] += 5
    report = measure_selection(tmp_path, selection)
    path = tmp_path / "survey.json"
    raw = manifest_bytes(report)
    path.write_bytes(raw)
    selected = {**source, "coverage_report": {"path": str(path), "sha256": sha256(raw).hexdigest()}}
    if state == "different-pose":
        with pytest.raises(ValueError, match="frame's fixed camera pose"):
            export_pi_observation(tmp_path / "bare.jpg", tmp_path / "with-projection", node_id=NODE,
                                  source={**selected, "fixed_pose_id": "pose-b"})
        return
    output = tmp_path / "with-projection"
    result = export_pi_observation(tmp_path / "bare.jpg", output, node_id=NODE, source=selected)
    data = (output / "latest.json").read_bytes()
    assert validate_archive_manifest(data, NODE, sha256(data).hexdigest()) == result
    assert "horizon_samples" in result["orientation"]
    if state != "same-pose":
        assert "zenith_projection" not in result["orientation"]
        return
    projected = result["orientation"]["zenith_projection"]
    assert projected["schema"] == "wanda.fixed-zenith-projection/v1" and projected["projection"] == "ARC"
    assert projected["north_image_bearing_deg"] == pytest.approx(37)
    assert result["orientation"]["sky_solution"] is None and "marker-0" not in data.decode()
    del result["provenance"]["fixed_pose_id"]
    incorrect = manifest_bytes(result)
    with pytest.raises(ValueError, match="pinned fixed pose"):
        validate_archive_manifest(incorrect, NODE, sha256(incorrect).hexdigest())


def test_refuses_provenance_mismatch_unpinned_image_and_bad_survey_geometry(tmp_path):
    _, selection = survey(tmp_path, "enclosed", obstructed=0)
    with pytest.raises(ValueError, match="differs from the selected observation"):
        measure_selection(tmp_path, {**selection, "provenance": "physical"})
    with pytest.raises(ValueError, match="manifest does not match"):
        measure_selection(tmp_path, {**selection, "manifest_sha256": "0" * 64})
    rays = selection["rays"]
    with pytest.raises(ValueError, match="inconsistent with its altitude bracket"):
        measure_selection(tmp_path, {**selection, "rays": [{**rays[0], "horizon_xy": rays[0]["visible_xy"]}, *rays[1:]]})
    with pytest.raises(ValueError, match="on the marked image ray"):
        measure_selection(tmp_path, {**selection, "rays": [{**rays[0], "visible_xy": marked_xy(90, 100)}, *rays[1:]]})
    with pytest.raises(ValueError, match="more than once"):
        measure_selection(tmp_path, {**selection, "rays": [*rays, rays[0]]})


@pytest.fixture
def surveyed_optics(tmp_path):
    _, selection = survey(tmp_path, source=OPTICS, imaging=IMAGING)
    report = measure_selection(tmp_path, selection)
    path = tmp_path / "coverage.json"
    raw = manifest_bytes(report)
    path.write_bytes(raw)
    return report, {**OPTICS, "coverage_report": {"path": str(path), "sha256": sha256(raw).hexdigest()}}


def test_qualifies_a_new_frame_using_the_exact_surveyed_optics(tmp_path, surveyed_optics):
    report, selected = surveyed_optics
    assert report["optics_profile"]["pi_imaging"] == IMAGING
    assert "lens_position_dioptres" not in report["optics_profile"]
    jpeg = tmp_path / "night.jpg"
    save_still_evidence(jpeg, np.zeros((280, 320, 3), dtype=np.uint8), {"LensPosition": 0.0},
                        "2025-01-02T00:00:00Z", {}, imaging=IMAGING)
    exported = export_pi_observation(jpeg, tmp_path / "night", node_id=NODE, source=selected)

    assert exported["capture_id"] != report["capture_id"]
    assert exported["field_of_view"] == report["field_of_view"]
    assert exported["provenance"]["coverage_report_sha256"] == selected["coverage_report"]["sha256"]
    assert exported["pi_imaging"] == IMAGING
    assert exported["lens_position_dioptres"] == 0.0
    orientation = exported["orientation"]
    assert orientation["sky_solution"] is None
    geometry = orientation["horizon_samples"]
    assert geometry["schema"] == "wanda.horizon-samples/v1"
    assert geometry["zenith_xy_px"] == CENTER
    assert len(geometry["samples"]) == 8
    assert geometry["samples"][0] == {"image_bearing_deg": 0, "state": "visible", "xy_px": [270, 140]}
    assert str(tmp_path) not in (tmp_path / "night/latest.json").read_text()
    assert "survey_method" not in geometry


def test_survey_and_night_frame_must_record_the_same_optical_assembly(tmp_path):
    source = {**OPTICS, "optical_assembly": "bare"}
    _, selection = survey(tmp_path, source=source, imaging=IMAGING)
    with pytest.raises(ValueError, match="optical assembly differs from the selected calibration"):
        measure_selection(tmp_path, {**selection, "assembly": "enclosed"})

    report = measure_selection(tmp_path, selection)
    assert report["assembly"] == report["optics_profile"]["optical_assembly"] == "bare"
    raw = manifest_bytes(report)
    path = tmp_path / "coverage.json"
    path.write_bytes(raw)
    selected = {**source, "coverage_report": {"path": str(path), "sha256": sha256(raw).hexdigest()}}
    jpeg = tmp_path / "night.jpg"
    save_still_evidence(jpeg, np.zeros((280, 320, 3), dtype=np.uint8), {}, "2025-01-02T00:00:00Z", {}, imaging=IMAGING)
    qualified = export_pi_observation(jpeg, tmp_path / "qualified", node_id=NODE, source=selected)
    assert qualified["provenance"]["optical_assembly"] == "bare"
    assert qualified["field_of_view"] == report["field_of_view"]

    for assembly, reason in (("enclosed", "optical assembly"), (None, "optics and imaging profile")):
        with pytest.raises(ValueError, match=reason):
            export_pi_observation(jpeg, tmp_path / "mismatch", node_id=NODE, source={**selected, "optical_assembly": assembly})
    assert not (tmp_path / "mismatch").exists()


def test_export_and_archive_keep_unsurveyed_sections_unresolved(tmp_path):
    _, selection = survey(tmp_path, assembly="enclosed", obstructed=90, source=OPTICS, imaging=IMAGING)
    selection["rays"][1].pop("horizon_xy")
    report = measure_selection(tmp_path, selection)
    path = tmp_path / "coverage.json"
    raw = manifest_bytes(report)
    path.write_bytes(raw)
    source = {**OPTICS, "coverage_report": {"path": str(path), "sha256": sha256(raw).hexdigest()}}
    exported = export_pi_observation(tmp_path / "enclosed.jpg", tmp_path / "archived", node_id=NODE, source=source)
    geometry = exported["orientation"]["horizon_samples"]
    assert geometry["samples"][1] == {"image_bearing_deg": 45, "state": "unrecorded", "xy_px": None}
    assert geometry["samples"][2] == {"image_bearing_deg": 90, "state": "outside_bracket", "xy_px": None}
    manifest = manifest_bytes(exported)
    assert validate_archive_manifest(manifest, NODE, sha256(manifest).hexdigest()) == exported
    geometry["samples"][2]["xy_px"] = [160, 230]
    invalid = manifest_bytes(exported)
    with pytest.raises(ValueError, match="Invalid surveyed horizon sample"):
        validate_archive_manifest(invalid, NODE, sha256(invalid).hexdigest())


@pytest.mark.parametrize("change", ["crop", "mode", "image", "transform", "lens", "setup", "mirror", "unobserved"])
def test_rejects_coverage_reuse_when_frame_profile_changes(tmp_path, surveyed_optics, change):
    _, selected = surveyed_optics
    jpeg = tmp_path / "night.jpg"
    imaging = dict(IMAGING)
    shape = (280, 320, 3)
    if change in ("crop", "unobserved"):
        imaging["scaler_crop_px"] = [17, 20, 783, 675] if change == "crop" else None
    elif change == "mode":
        imaging["sensor_bit_depth"] = 10
    elif change == "image":
        shape = (240, 320, 3)
    elif change == "transform":
        imaging["transform"] = {**IMAGING["transform"], "hflip": True}
    elif change == "lens":
        selected["lens"] = "different-lens"
    elif change == "setup":
        selected["optics_setup_id"] = "different-assembly"
    elif change == "mirror":
        selected["mirrored"] = True
    save_still_evidence(jpeg, np.zeros(shape, dtype=np.uint8), {}, "2025-01-02T00:00:00Z", {}, imaging=imaging)
    with pytest.raises(ValueError, match="does not match the frame's optics"):
        export_pi_observation(jpeg, tmp_path / "night", node_id=NODE, source=selected)
    assert not (tmp_path / "night").exists()


def test_rejects_different_report_bytes_and_wrong_sensor_label(tmp_path, surveyed_optics):
    _, selected = surveyed_optics
    jpeg = tmp_path / "bare.jpg"
    with pytest.raises(ValueError, match="does not match the still evidence"):
        export_pi_observation(jpeg, tmp_path / "night", node_id=NODE, source={**selected, "sensor": "wrong-sensor"})
    (tmp_path / "coverage.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match="does not match the selected SHA-256"):
        export_pi_observation(jpeg, tmp_path / "night", node_id=NODE, source=selected)
