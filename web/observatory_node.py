"""Attach the protected observatory API to the camera already owned by WANDA."""

from hashlib import sha256
from pathlib import Path

from camera.pi_still import PiStillProfile
from dev_tools.export_pi_observation import load_object, select_provenance, selected_coverage, verify_coverage
from utils.observation import OBSERVATORY_PREFIX
from utils.observation_files import MAX_MANIFEST_BYTES, read_archive_file
from web.mount_readback import register_mount_readback
from web.observation_archive import create_archive_app
from web.observation_capture import CaptureJournal, pi_still_recorder
from web.observation_home import create_home_authorizer


def create_configured_observatory(path, camera):
    """Select the startup image and grants from a trusted operator configuration."""
    settings = load_object(read_archive_file(Path(path).resolve(strict=True), MAX_MANIFEST_BYTES), "Observatory configuration")
    node = settings["node_id"]
    bundle = Path(settings["bundle"]).resolve(strict=True)
    authorize = create_home_authorizer(
        settings["home_origin"], node_id=node, readers=settings["readers"], capturers=settings["capturers"],
    )
    revision = settings["revision"]
    journal, recorder = None, None
    if settings["capturers"]:
        if getattr(camera, "source", None) != "pi" or not callable(getattr(camera, "capture_file_once", None)):
            raise ValueError("Protected capture requires WANDA's initialized Raspberry Pi camera")
        raw = read_archive_file(bundle / "latest.json", MAX_MANIFEST_BYTES)
        if sha256(raw).hexdigest() != revision:
            raise ValueError("Select the exact startup observation revision")
        selected = load_object(raw, "Startup observation")
        source = settings["source"]
        physical = select_provenance(source)
        field, coverage = selected_coverage(source)
        baseline = selected["provenance"]
        mirrored = source.get("mirrored", False)
        if (physical["kind"] != "physical" or any(baseline.get(key) != physical[key] for key in ("kind", "sensor", "lens"))
                or selected.get("field_of_view") != field
                or type(mirrored) is not bool or selected["orientation"]["mirrored"] is not mirrored):
            raise ValueError("Protected capture requires a physical startup observation with the selected optics and image orientation")
        if coverage is not None:
            verify_coverage(selected, coverage)
        expected_coverage = source["coverage_report"]["sha256"] if coverage is not None else None
        if baseline.get("coverage_report_sha256") != expected_coverage:
            raise ValueError("The startup observation and capture configuration must pin the same coverage report")
        model = getattr(camera, "sensor_model", None)
        if not isinstance(model, str) or model.casefold() != physical["sensor"].casefold():
            raise ValueError("The opened Pi sensor does not match the selected observation")
        still_mode = getattr(camera, "selected_still_mode", None)
        if still_mode is not None:
            imaging = selected.get("pi_imaging")
            if not isinstance(imaging, dict) or (imaging.get("sensor_output_size_px"), imaging.get("sensor_bit_depth")) != (
                list(still_mode[:2]), still_mode[2],
            ):
                raise ValueError("The startup observation must verify the selected Pi still mode")
        profile = None
        if "capture_profile" in settings:
            try:
                profile = PiStillProfile(**settings["capture_profile"])
            except TypeError as error:
                raise ValueError("The capture profile requires an exposure, analogue gain and both tolerances") from error
            if not profile.matches(selected.get("exposure_us"), selected.get("analogue_gain")):
                raise ValueError("The startup observation does not verify the selected capture profile")
        journal = CaptureJournal(settings["journal"])
        recorder = pi_still_recorder(camera, source, still_profile=profile)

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
