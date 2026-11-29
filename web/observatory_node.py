"""Attach the protected observatory API to the camera already owned by WANDA."""

from hashlib import sha256
from pathlib import Path

from camera.pi_still import PiStillProfile
from dev_tools.export_pi_observation import (
    apply_coverage, load_object, measured_field_of_view, optics_profile, select_provenance, selected_coverage, verify_coverage,
)
from dev_tools.record_pi_dark import read_verified_light
from utils.observation import OBSERVATORY_PREFIX, SHA256_HEX, manifest_bytes
from utils.observation_files import MAX_MANIFEST_BYTES, read_archive_file, validate_archive_manifest
from web.mount_readback import register_mount_readback
from web.observation_archive import create_archive_app
from web.observation_capture import CaptureJournal, pi_still_recorder
from web.observation_home import create_home_authorizer


def read_first_light_binding(reference, *, observation, revision, coverage=None, coverage_sha256=None):
    if (
        not isinstance(reference, dict) or set(reference) != {"run", "report_sha256", "capture_id"}
        or not isinstance(reference["run"], str) or not Path(reference["run"]).is_absolute()
        or not isinstance(reference["report_sha256"], str) or not SHA256_HEX.fullmatch(reference["report_sha256"])
    ):
        raise ValueError("Select the first-light run by absolute path, exact report SHA-256 and capture ID")
    light, original, _ = read_verified_light(reference["run"], reference["capture_id"], report_sha256=reference["report_sha256"])
    if (light["node_id"] != observation["node_id"] or light["optics"] != optics_profile(observation)
            or measured_field_of_view(observation) is None):
        raise ValueError("The first-light frame must match the startup observation and its measured field of view")
    if light["manifest_sha256"] != revision:
        if coverage is None:
            raise ValueError("The first-light frame must match the startup observation and its measured field of view")
        derived = apply_coverage(original, coverage, coverage_sha256)
        if sha256(manifest_bytes(derived)).hexdigest() != revision:
            raise ValueError("The startup revision must match the original first-light frame with only the selected survey applied")
    if "first_light_clock_state" in light and light["first_light_clock_state"] != "verified":
        raise ValueError("The selected first-light run did not pass its requested clock check")
    if "first_light_gain_within_tolerance" in light and light["first_light_gain_within_tolerance"] is not True:
        raise ValueError("The selected first-light frame did not verify the requested analogue gain")
    if "first_light_focus_verified" in light and light["first_light_focus_verified"] is not True:
        raise ValueError("The selected first-light frame did not verify the requested focus position")
    return light


def check_startup_still_mode(observation, mode):
    if mode is not None:
        imaging = observation.get("pi_imaging")
        if not isinstance(imaging, dict) or (imaging.get("sensor_output_size_px"), imaging.get("sensor_bit_depth")) != (
            list(mode[:2]), mode[2],
        ):
            raise ValueError("The startup observation must verify the selected Pi still mode")


def validate_capture_binding(settings, observation):
    """Verify the local capture selection without opening a camera or creating a journal."""
    source = settings["source"]
    physical = select_provenance(source)
    field, coverage = selected_coverage(source)
    baseline = observation["provenance"]
    mirrored = source.get("mirrored", False)
    if (physical["kind"] != "physical"
            or any(baseline.get(key) != physical.get(key)
                   for key in ("kind", "sensor", "lens", "optics_setup_id", "fixed_pose_id", "optical_assembly"))
            or observation.get("field_of_view") != field
            or type(mirrored) is not bool or observation["orientation"]["mirrored"] is not mirrored):
        raise ValueError("Protected capture requires a physical startup observation with the selected optics and image orientation")
    if coverage is not None:
        verify_coverage(observation, coverage)
    expected_coverage = source["coverage_report"]["sha256"] if coverage is not None else None
    if baseline.get("coverage_report_sha256") != expected_coverage:
        raise ValueError("The startup observation and capture configuration must pin the same coverage report")

    profile, light = None, None
    if "capture_profile" in settings:
        try:
            profile = PiStillProfile(**settings["capture_profile"])
        except TypeError as error:
            raise ValueError("The capture profile requires an exposure, analogue gain and both tolerances") from error
    if "first_light" in settings:
        light = read_first_light_binding(settings["first_light"], observation=observation, revision=settings["revision"],
                                         coverage=coverage, coverage_sha256=expected_coverage)
        measured = (light["exposure_us"], light["analogue_gain"])
        if profile is None:
            profile = PiStillProfile(*measured, exposure_tolerance_us=0, analogue_gain_tolerance=0)
        elif (profile.exposure_us, profile.analogue_gain) != measured:
            raise ValueError("The capture profile must use the measured first-light exposure and gain as its targets")
    if profile is not None and not profile.matches(observation.get("exposure_us"), observation.get("analogue_gain")):
        raise ValueError("The startup observation does not verify the selected capture profile")
    CaptureJournal.check_location(settings["journal"])
    return profile, light


def select_node_archive(path):
    """Resolve the startup archive and Home authority from the operator configuration."""
    settings = load_object(read_archive_file(Path(path).resolve(strict=True), MAX_MANIFEST_BYTES), "Observatory configuration")
    bundle = Path(settings["bundle"]).resolve(strict=True)
    authorize = create_home_authorizer(
        settings["home_origin"], node_id=settings["node_id"], readers=settings["readers"], capturers=settings["capturers"],
    )
    return settings, bundle, authorize


def create_configured_observatory(path, camera):
    """Select the startup image and grants from a trusted operator configuration."""
    settings, bundle, authorize = select_node_archive(path)
    node = settings["node_id"]
    revision = settings["revision"]
    journal, recorder = None, None
    if settings["capturers"]:
        if getattr(camera, "source", None) != "pi" or not callable(getattr(camera, "capture_file_once", None)):
            raise ValueError("Protected capture requires WANDA's initialized Raspberry Pi camera")
        raw = read_archive_file(bundle / "latest.json", MAX_MANIFEST_BYTES)
        selected = validate_archive_manifest(raw, node, revision)
        profile, light = validate_capture_binding(settings, selected)
        model = getattr(camera, "sensor_model", None)
        if not isinstance(model, str) or model.casefold() != selected["provenance"]["sensor"].casefold():
            raise ValueError("The opened Pi sensor does not match the selected observation")
        still_mode = getattr(camera, "selected_still_mode", None)
        check_startup_still_mode(selected, still_mode)
        if light is not None:
            if getattr(camera, "opened_camera_id", None) != light["camera_id"]:
                raise ValueError("The opened Pi camera ID does not match the selected first-light camera")
            if still_mode is None:
                raise ValueError("Select the exact still mode verified by the first-light frame")
        journal = CaptureJournal(settings["journal"])
        recorder = pi_still_recorder(
            camera, settings["source"], still_profile=profile, expected_optics=optics_profile(selected),
            focus_dioptres=None if light is None else light.get("requested_lens_position_dioptres"),
        )

    archive = create_archive_app(bundle, node_id=node, revision=revision, authorize=authorize, journal=journal, recorder=recorder)
    if "mount_readback" in settings:
        register_mount_readback(archive, node, settings["mount_readback"])
    return archive


def attach_observatory(application, archive):
    """Keep observation authority local to its routes inside the owning process."""
    legacy = application.wsgi_app

    def dispatch(environ, start_response):
        path = environ.get("PATH_INFO", "")
        handler = archive if path == OBSERVATORY_PREFIX or path.startswith(OBSERVATORY_PREFIX + "/") else legacy
        return handler(environ, start_response)

    application.wsgi_app = dispatch
