from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import numpy as np
from PIL import Image
import pytest

from camera.pi_still import save_still_evidence
from dev_tools import verify_observation_delivery as delivery
from dev_tools.export_pi_observation import export_pi_observation
from tests.test_fixed_fov import IMAGING, OPTICS
from tests.test_observation_archive import BUNDLE
from tests.test_observation_capture import SimulatedCamera, recorder
from tests.test_observatory_node import save_frame
from utils.observation import OBSERVATORY_PREFIX, manifest_bytes
from utils.observation_files import load_archive
from web.observation_access import ObservationAccess
from web.observation_archive import create_archive_app
from web.observation_capture import CAPTURE_AVAILABILITY_PATH, CAPTURE_PATH, CaptureJournal


SESSION = "r" * 43
ROOT = "https://wanda.example/api/observatory/v1"
PRECISE_UTC_BUNDLE = BUNDLE.with_name("fixed-night-precise-utc-v1")


@pytest.fixture
def connect(monkeypatch):
    def bind(bundle, mutate=None):
        manifest = (bundle / "latest.json").read_bytes()
        observation = json.loads(manifest)
        node = observation["node_id"]
        revision = sha256(manifest).hexdigest()

        def authorize(request, selected, operation):
            cookie = request.cookies.get("__Host-home")
            if cookie == SESSION and selected == node and operation == "read":
                return ObservationAccess("test-reader", True)
            return ObservationAccess(None)

        app = create_archive_app(bundle, node_id=node, revision=revision, authorize=authorize)
        client = app.test_client(use_cookies=False)
        requests = []

        class FixtureConnection:
            def __init__(self, host, port, *, timeout):
                assert (host, port, timeout) == ("wanda.example", None, 10)

            def request(self, method, path, *, headers):
                requests.append((method, path, dict(headers)))
                self.response = client.get(path, headers=headers)
                if mutate:
                    mutate(self.response, path, headers)

            def getresponse(self):
                return SimpleNamespace(
                    status=self.response.status_code, getheader=self.response.headers.get,
                    read=BytesIO(self.response.get_data()).read,
                )

            def close(self):
                self.response.close()

        monkeypatch.setattr(delivery, "HTTPSConnection", FixtureConnection)
        return observation, {"node": node, "revision": revision, "provenance": observation["provenance"]["kind"]}, requests
    return bind


def test_verified_read_pairs_private_denials_with_revision_pinned_authorized_bytes(connect):
    expected, selected, requests = connect(BUNDLE)
    observation = delivery.verify_archive_delivery(delivery.ArchiveReader(ROOT, SESSION), **selected)
    assert observation == expected
    for index, resource in enumerate(("status", "latest.json", observation["image"]["path"])):
        anonymous, authorized = requests[2 * index:2 * index + 2]
        assert anonymous[:2] == authorized[:2] == ("GET", "/api/observatory/v1/" + resource)
        assert "Cookie" not in anonymous[2] and authorized[2]["Cookie"] == "__Host-home=" + SESSION
        assert authorized[2].get("Wanda-Observation-Revision") == (None if index == 0 else selected["revision"])


def stage_cli(monkeypatch, target, selected, *extra):
    session_file = target.parent / "session.txt"
    session_file.write_text(SESSION)
    session_file.chmod(0o600)
    monkeypatch.setattr("sys.argv", [
        "verify_observation_delivery", ROOT, "--node-id", selected["node"], "--revision", selected["revision"],
        "--provenance", selected["provenance"], "--session-file", str(session_file), "--stage-bundle", str(target), *extra,
    ])


def test_stage_bundle_keeps_exact_authorized_bytes_and_never_replaces_a_bundle(tmp_path, connect, monkeypatch, capsys):
    observation, selected, requests = connect(BUNDLE)
    target = tmp_path / "receiver"
    stage_cli(monkeypatch, target, selected)
    assert delivery.main() == 0
    assert json.loads(capsys.readouterr().out)["bundle_staged"] is True
    assert target.stat().st_mode & 0o777 == 0o700
    manifest, restored, jpeg = load_archive(target, selected["node"], selected["revision"])
    assert manifest == (BUNDLE / "latest.json").read_bytes()
    assert restored == observation and jpeg == (BUNDLE / observation["image"]["path"]).read_bytes()
    assert {path.relative_to(target).as_posix() for path in target.rglob("*") if path.is_file()} == {
        "latest.json", "status.json", observation["image"]["path"],
    }
    state = json.loads((target / "status.json").read_bytes())
    assert state["availability"] == "archived" and state["observation_revision"] == selected["revision"]
    assert state["latest_capture_id"] == restored["capture_id"] and state["mode"] == "fixture"
    assert len(requests) == 6

    with pytest.raises(SystemExit) as refused:
        delivery.main()
    assert refused.value.code == 1
    assert load_archive(target, selected["node"], selected["revision"]) == (manifest, restored, jpeg)


def test_stage_bundle_with_poster_pins_both_jpegs_and_keeps_the_original(tmp_path, connect, monkeypatch, capsys):
    observation, selected, requests = connect(BUNDLE)
    target = tmp_path / "receiver"
    stage_cli(monkeypatch, target, selected, "--stage-holodeck-poster")

    assert delivery.main() == 0
    report = json.loads(capsys.readouterr().out)
    poster = (target / "poster.jpg").read_bytes()
    assert report["bundle_staged"] and report["staged_holodeck_poster"] == {
        "path": "poster.jpg", "width_px": 320, "height_px": 240,
        "byte_count": len(poster), "sha256": sha256(poster).hexdigest(),
    }
    delivery.validate_archive_jpeg(poster, report["staged_holodeck_poster"])
    assert len(poster) <= delivery.MAX_POSTER_BYTES and len(requests) == 6
    assert load_archive(target, selected["node"], selected["revision"]) == (
        (BUNDLE / "latest.json").read_bytes(), observation, (BUNDLE / observation["image"]["path"]).read_bytes(),
    )


def test_poster_preserves_stored_axes_and_exact_sensor_aspect_ratio():
    width, height = 4056, 3040
    image = {"width_px": width, "height_px": height}
    frame = Image.new("RGB", (width, height), (220, 30, 20))
    frame.paste((20, 50, 225), (width // 2, 0, width, height))
    exif = Image.Exif()
    exif[274] = 6  # A presentation rotation must not turn the stored axes.
    source = BytesIO()
    frame.save(source, format="JPEG", exif=exif)
    archive = delivery.VerifiedArchive({"image": image}, {}, b"", source.getvalue())

    poster, size = delivery.make_holodeck_poster(archive)
    with Image.open(BytesIO(poster)) as decoded:
        assert decoded.size == size == (507, 380)
        assert 274 not in decoded.getexif()
        assert decoded.getpixel((10, 10))[0] > 200
        assert decoded.getpixel((size[0] - 11, 10))[2] > 200


def test_staging_refuses_an_unscalable_poster_without_leaving_partial_output(tmp_path):
    archive = delivery.VerifiedArchive({"image": {"width_px": 101, "height_px": 51}}, {}, b"", b"")
    target = tmp_path / "receiver"
    with pytest.raises(ValueError, match="no smaller exact-aspect poster"):
        delivery.stage_archive_bundle(target, archive, holodeck_poster=True)
    assert not target.exists()


def test_stage_bundle_leaves_no_output_after_a_later_requested_check_fails(tmp_path, connect, monkeypatch):
    _, selected, _ = connect(BUNDLE)
    target, projection, jpeg = (tmp_path / filename for filename in ("receiver", "projection.json", "other.jpg"))
    projection.write_text('{"phase":"live"}')
    jpeg.write_bytes(b"another image")
    stage_cli(monkeypatch, target, selected, "--holodeck-projection", str(projection), "--holodeck-jpeg", str(jpeg))
    with pytest.raises(SystemExit) as refused:
        delivery.main()
    assert refused.value.code == 1
    assert not target.exists()


def test_stage_bundle_requires_a_private_directory_and_cleans_up_a_failed_write(tmp_path, connect, monkeypatch):
    _, selected, _ = connect(BUNDLE)
    reader = delivery.ArchiveReader(ROOT, SESSION)
    archive = delivery.read_verified_archive(reader, **selected)
    target = tmp_path / "receiver"
    tmp_path.chmod(0o755)
    with pytest.raises(ValueError, match="existing private directory"):
        delivery.stage_archive_bundle(target, archive)
    assert not target.exists()

    tmp_path.chmod(0o700)
    original_write = Path.write_bytes

    def write(path, data):
        if path.name == ".latest.json.tmp":
            raise OSError("write interrupted")
        return original_write(path, data)

    monkeypatch.setattr(Path, "write_bytes", write)
    with pytest.raises(OSError, match="write interrupted"):
        delivery.stage_archive_bundle(target, archive)
    assert not target.exists()


@pytest.mark.parametrize(("case", "error"), [
    ("disclosure", "private denial"),
    ("missing_cache", "private, no-store"),
    ("changed_revision", "manifest response changed revision"),
    ("changing_selection", "returned HTTP 409"),
    ("redirect", "returned HTTP 302"),
    ("bad_jpeg", "JPEG does not match"),
])
def test_refuses_public_mixed_unpinned_redirected_and_changed_media(connect, case, error):
    def mutate(response, path, headers):
        if case == "disclosure" and "Cookie" not in headers:
            response.headers["Wanda-Observation-Revision"] = "0" * 64
        if path.endswith("/latest.json") and "Cookie" in headers:
            if case == "missing_cache":
                response.headers["Cache-Control"] = "public"
            elif case == "changed_revision":
                response.headers["Wanda-Observation-Revision"] = "0" * 64
            elif case == "changing_selection":
                response.status_code = 409
            elif case == "redirect":
                response.status_code = 302
                response.headers["Location"] = "https://unexpected.example/artifact"
        if case == "bad_jpeg" and path.endswith(".jpg") and "Cookie" in headers:
            response.set_data(b"substituted JPEG")

    _, selected, _ = connect(BUNDLE, mutate=mutate)
    with pytest.raises(ValueError, match=error):
        delivery.verify_archive_delivery(delivery.ArchiveReader(ROOT, SESSION), **selected)


@pytest.mark.parametrize("url", [
    "http://wanda.example/observation-data", "https://user@wanda.example/observation-data",
    "https://wanda.example/space/../obs", "https://wanda.example/observation-data?token=secret", "https://wanda.example/",
])
def test_archive_base_must_have_explicit_https_authority_and_route(url):
    with pytest.raises(ValueError, match="exact HTTPS archive"):
        delivery.ArchiveReader(url, SESSION)


def test_physical_delivery_requires_measured_optics_even_with_a_verified_jpeg(tmp_path, connect):
    jpeg = tmp_path / "fixture.jpg"
    save_frame(jpeg, 1)
    source = {"kind": "physical", "sensor": "sensor-fixture", "lens": "lens-fixture", "clock_source": "fixture"}
    for field in (False, True):
        bundle = tmp_path / f"bundle-{field}"
        if field:
            source["field_of_view"] = {"horizontal_deg": 175, "vertical_deg": 179, "method": "fixture survey"}
        export_pi_observation(jpeg, bundle, node_id="wanda-physical-format-fixture", source=source)
        _, selected, _ = connect(bundle)
        reader = delivery.ArchiveReader(ROOT, SESSION)
        if field:
            assert delivery.verify_archive_delivery(reader, **selected)["field_of_view"] == source["field_of_view"]
        else:
            with pytest.raises(ValueError, match="field of view"):
                delivery.verify_archive_delivery(reader, **selected)


@pytest.mark.parametrize(("changed", "error"), [
    (None, None),
    ("sidecar", "does not match the original Pi still"),
    ("manifest_controls", "does not match the original Pi still"),
    ("manifest_focus", "does not match the original Pi still"),
    ("receiver_rounds", "does not preserve the original UTC timestamp"),
])
def test_delivery_matches_original_pi_evidence_and_keeps_submillisecond_time(tmp_path, connect, monkeypatch, capsys, changed, error):
    original = tmp_path / "night.jpg"
    received = "2026-01-02T00:00:01.234567Z"
    save_still_evidence(original, np.zeros((8, 10, 3), dtype=np.uint8),
                        {"ExposureTime": 100_000, "AnalogueGain": 1.25, "LensPosition": 0.0},
                        received, {}, imaging=IMAGING)
    bundle = tmp_path / "archive"
    export_pi_observation(original, bundle, node_id="wanda-timing-fixture", source={
        **OPTICS, "field_of_view": {"horizontal_deg": 178, "vertical_deg": 179, "method": "Scripted angular fixture"},
    })
    if changed in ("manifest_controls", "manifest_focus"):
        path = bundle / "latest.json"
        manifest = json.loads(path.read_bytes())
        if changed == "manifest_controls":
            manifest["exposure_us"] += 10_000
        else:
            manifest["lens_position_dioptres"] = 0.5
        path.write_bytes(manifest_bytes(manifest))
    observation, selected, _ = connect(bundle)
    sidecar = tmp_path / ".wanda-frame-night.jpg.json"
    record_digest = sha256(sidecar.read_bytes()).hexdigest()
    if changed == "sidecar":
        sidecar.write_bytes(sidecar.read_bytes() + b"\n")
    image = observation["image"]
    projection = {
        "nodeId": observation["node_id"], "captureId": observation["capture_id"], "revision": selected["revision"],
        "simulated": False, "clock": observation["provenance"]["clock"],
        "capturedAt": "2026-01-02T00:00:01.234Z" if changed == "receiver_rounds" else received,
        "exposureUs": observation["exposure_us"], "analogueGain": observation["analogue_gain"],
        "width": image["width_px"], "height": image["height_px"], "sha256": image["sha256"],
        "orientation": observation["orientation"], "phase": "latest",
    }
    projection_file, eyepiece, target = (tmp_path / name for name in ("projection.json", "eyepiece.jpg", "received"))
    projection_file.write_bytes(manifest_bytes(projection))
    eyepiece.write_bytes((bundle / image["path"]).read_bytes())
    stage_cli(monkeypatch, target, selected, "--pi-still", str(original), "--holodeck-projection", str(projection_file),
              "--holodeck-jpeg", str(eyepiece))
    if error is not None:
        with pytest.raises(SystemExit) as refused:
            delivery.main()
        assert refused.value.code == 1 and error in capsys.readouterr().err
        assert not target.exists()
        return

    assert delivery.main() == 0
    proof = json.loads(capsys.readouterr().out)
    assert proof["pi_still"] == {"source_record_sha256": record_digest, "completed_at_utc": received,
                                 "exposure_us": 100_000, "analogue_gain": 1.25, "lens_position_dioptres": 0.0}
    assert proof["holodeck"]["original_sha256"] == sha256(original.read_bytes()).hexdigest()
    assert (target / "latest.json").read_bytes() == (bundle / "latest.json").read_bytes()


def test_holodeck_projection_and_original_jpeg_must_match_the_same_observation(connect):
    observation, selected, _ = connect(BUNDLE)
    image = observation["image"]
    original = (BUNDLE / image["path"]).read_bytes()
    projection = {
        "nodeId": observation["node_id"], "captureId": observation["capture_id"], "revision": selected["revision"],
        "simulated": True, "clock": observation["provenance"]["clock"], "capturedAt": observation["completed_at_utc"],
        "exposureUs": observation["exposure_us"], "analogueGain": observation["analogue_gain"],
        "width": image["width_px"], "height": image["height_px"], "sha256": image["sha256"],
        "orientation": observation["orientation"], "phase": "latest",
    }
    compare = delivery.verify_holodeck_projection
    assert compare(observation, selected["revision"], projection, original)["original_sha256"] == image["sha256"]
    for change in (
        {"phase": "live"}, {"revision": "0" * 64}, {"exposureUs": observation["exposure_us"] + 1},
        {"orientation": {**observation["orientation"], "mirrored": 0}},
    ):
        with pytest.raises(ValueError, match="Holodeck projection differs"):
            compare(observation, selected["revision"], {**projection, **change}, original)
    with pytest.raises(ValueError, match="JPEG does not match"):
        compare(observation, selected["revision"], projection, original[:-1])

    orientation = observation["orientation"]
    orientation["horizon_samples"] = {
        "schema": "wanda.horizon-samples/v1", "zenith_xy_px": [0.0, 240.0],
        "samples": [{"image_bearing_deg": 0, "state": "visible", "xy_px": [550.0, 240.0]}],
    }
    shared = {**orientation, "horizon_samples": {**orientation["horizon_samples"], "zenith_xy_px": [0, 240]}}
    assert compare(observation, selected["revision"], {**projection, "orientation": shared}, original)["projection_verified"]
    shared["horizon_samples"]["zenith_xy_px"][0] = False
    with pytest.raises(ValueError, match="Holodeck projection differs"):
        compare(observation, selected["revision"], {**projection, "orientation": shared}, original)


def test_precise_fixture_requires_the_original_utc_string_in_the_room(connect):
    _, selected, _ = connect(PRECISE_UTC_BUNDLE)
    archive = delivery.read_verified_archive(delivery.ArchiveReader(ROOT, SESSION), **selected)
    observation, revision = archive.observation, selected["revision"]
    status = json.loads((PRECISE_UTC_BUNDLE / "status.json").read_bytes())
    assert (status["node_id"], status["latest_capture_id"]) == (observation["node_id"], observation["capture_id"])
    assert archive.jpeg == (BUNDLE / "media/wanda-fixture-01-000002.jpg").read_bytes()
    image = observation["image"]
    captured_at = "2025-11-28T03:00:01.100567Z"
    assert observation["completed_at_utc"] == captured_at
    projection = {
        "nodeId": observation["node_id"], "captureId": observation["capture_id"], "revision": revision,
        "simulated": True, "clock": observation["provenance"]["clock"], "capturedAt": captured_at,
        "exposureUs": observation["exposure_us"], "analogueGain": observation["analogue_gain"],
        "width": image["width_px"], "height": image["height_px"], "sha256": image["sha256"],
        "orientation": observation["orientation"], "phase": "latest",
    }
    compare = delivery.verify_holodeck_projection
    assert compare(observation, revision, projection, archive.jpeg)["projection_verified"]
    for timestamp in ("2025-11-28T03:00:01.100Z", "2025-11-28T03:00:01.100567+00:00"):
        with pytest.raises(ValueError, match="does not preserve the original UTC timestamp"):
            compare(observation, revision, {**projection, "capturedAt": timestamp}, archive.jpeg)


@pytest.mark.parametrize(("case", "error"), [
    ("accepted", None),
    ("different_capture", "does not confirm the selected observation"),
    ("incomplete", "does not confirm the selected observation"),
    ("wrong_prior_revision", "returned HTTP 409"),
    ("other_actor", "returned HTTP 404"),
    ("missing_grant", "returned HTTP 403"),
    ("leaked_capture_session", "anonymous capture availability"),
    ("missing_capture_session", "Capture permission is unavailable"),
])
def test_remote_capture_receipt_matches_verified_wanda_web_selection(tmp_path, monkeypatch, case, error):
    manifest = (BUNDLE / "latest.json").read_bytes()
    node = json.loads(manifest)["node_id"]
    startup = sha256(manifest).hexdigest()
    camera = SimulatedCamera()
    journal = CaptureJournal(tmp_path / "journal")
    request_id = "operator-shot"
    receipt, created = journal.capture(node, "original", request_id, startup, startup, recorder(camera))
    assert created
    revision = receipt["observation_revision"]
    journal.select_archive(node, revision, expected=None, provenance="simulated")

    def authorize(request, selected, operation):
        if request.cookies.get("__Host-home") != SESSION:
            return ObservationAccess(None)
        actor = "other" if case == "other_actor" else "original"
        return ObservationAccess(actor, selected == node and (operation == "read" or case != "missing_grant"))

    client = create_archive_app(BUNDLE, node_id=node, revision=startup, authorize=authorize,
                                journal=journal, recorder=recorder(camera)).test_client(use_cookies=False)
    trace = []
    session_tag = "c" * 64
    data_route = "/wanda/observation-data"
    capture_route = "/wanda/observation-capture"

    class FixtureConnection:
        def __init__(self, host, port, *, timeout):
            assert (host, port, timeout) == ("wanda.example", None, 10)

        def request(self, method, path, *, headers):
            assert method == "GET"
            trace.append((path, dict(headers)))
            target = urlsplit(path)
            if target.path == capture_route:
                availability = target.query == "availability=1"
                if "Cookie" in headers and not availability:
                    assert headers[delivery.CAPTURE_SESSION_HEADER] == session_tag
                upstream = CAPTURE_AVAILABILITY_PATH if availability else CAPTURE_PATH + "?" + target.query
            else:
                assert target.path.startswith(data_route + "/")
                upstream = OBSERVATORY_PREFIX + target.path.removeprefix(data_route)
            self.response = client.get(upstream, headers=headers)
            if upstream == CAPTURE_AVAILABILITY_PATH:
                if (self.response.status_code == 200 and case != "missing_capture_session"
                        or self.response.status_code == 401 and case == "leaked_capture_session"):
                    self.response.headers[delivery.CAPTURE_SESSION_HEADER] = session_tag
            if upstream.startswith(CAPTURE_PATH + "?") and self.response.status_code == 200:
                payload = self.response.get_json()
                if case == "different_capture":
                    payload["data"]["receipt"]["capture_id"] = "different-capture"
                if case == "incomplete":
                    payload["data"]["state"] = "outcome_uncertain"
                    payload["data"].pop("receipt")
                self.response.set_data(json.dumps(payload))

        def getresponse(self):
            return SimpleNamespace(status=self.response.status_code, getheader=self.response.headers.get,
                                   read=BytesIO(self.response.get_data()).read)

        def close(self):
            self.response.close()

    monkeypatch.setattr(delivery, "HTTPSConnection", FixtureConnection)
    reader = delivery.ArchiveReader("https://wanda.example" + data_route, SESSION)
    observation = delivery.verify_archive_delivery(reader, node=node, revision=revision, provenance="simulated")
    assert observation["capture_id"] == receipt["capture_id"]
    command = (request_id, "0" * 64 if case == "wrong_prior_revision" else startup)
    if error:
        with pytest.raises(ValueError, match=error):
            delivery.verify_capture_delivery(reader, observation, revision, *command)
    else:
        report = delivery.verify_capture_delivery(reader, observation, revision, *command)
        assert report == {"request_id": request_id, "observed_revision": startup, "receipt_verified": True}
        status_reads = trace[-2:]
        assert status_reads[0][0] == status_reads[1][0] == (
            capture_route + "?request_id=" + request_id + "&observed_revision=" + startup
        )
        assert status_reads[0][1] == {"Accept": "application/json"}
        assert status_reads[1][1][delivery.CAPTURE_SESSION_HEADER] == session_tag
    assert camera.requests == 1


def test_capture_verification_requires_an_original_request_and_the_wanda_web_route():
    observation = {"node_id": "wanda-one", "capture_id": "one-still"}
    reader = delivery.ArchiveReader(ROOT, SESSION)
    with pytest.raises(ValueError, match="prior observation revision"):
        delivery.verify_capture_delivery(reader, observation, "1" * 64, "original-request", "1" * 64)
    with pytest.raises(ValueError, match="exact original capture request"):
        delivery.verify_capture_delivery(reader, observation, "1" * 64, "bad&id", "2" * 64)
    with pytest.raises(ValueError, match="observation-data route"):
        delivery.verify_capture_delivery(reader, observation, "1" * 64, "original-request", "2" * 64)


@pytest.mark.parametrize(("case", "error", "requests_expected"), [
    ("accepted", None, 4),
    ("public_room", "anonymous Holodeck request", 1),
    ("public_media", "anonymous Holodeck request", 3),
    ("other_room", "already be in the selected Holodeck room", 2),
    ("off_origin", "selected origin", 2),
    ("redirect", "returned HTTP 302", 4),
    ("departed", "returned HTTP 404", 4),
    ("stale_projection", "projection differs", 4),
    ("bad_media", "JPEG does not match", 4),
    ("cached_media", "private, no-store", 4),
])
def test_receiving_room_uses_isolated_sessions_exact_scope_and_original(connect, monkeypatch, case, error, requests_expected):
    observation, selected, _ = connect(BUNDLE)
    room_id = "nix-observatory"
    space_path = "/holodeck/api/space"
    image = observation["image"]
    media_path = f"{space_path}/wanda/media/{selected['node']}/{observation['capture_id']}/{image['sha256']}/full.jpg"
    projection = {
        "phase": "latest", "simulated": True, "clock": observation["provenance"]["clock"],
        "nodeId": selected["node"], "captureId": observation["capture_id"], "revision": selected["revision"],
        "capturedAt": observation["completed_at_utc"], "orientation": observation["orientation"],
        "exposureUs": observation["exposure_us"], "analogueGain": observation["analogue_gain"],
        "width": image["width_px"], "height": image["height_px"], "sha256": image["sha256"], "eyepiece": media_path,
    }
    expected_cookie = f"__Host-home={'h' * 43}; holodeck_session={'a' * 40}"
    requests = []

    class RoomConnection:
        def __init__(self, host, port, *, timeout):
            assert (host, port, timeout) == ("holodeck.example", None, 10)

        def request(self, method, path, *, headers):
            requests.append((method, path, headers.get("Cookie")))
            authorized = headers.get("Cookie") == expected_cookie
            assert method == "GET" and path in (space_path, media_path)
            assert authorized or "Cookie" not in headers
            status, body, response = 401, b"", {}
            if path == space_path:
                if authorized or case == "public_room":
                    if case == "off_origin":
                        projection["eyepiece"] = "//unexpected.example" + media_path
                    if case == "stale_projection":
                        projection["revision"] = "0" * 64
                    status, response = 200, {"Content-Type": "application/json"}
                    body = json.dumps({
                        "id": "foyer" if case == "other_room" else room_id,
                        "wandaObservatory": projection,
                    }).encode()
            elif authorized or case == "public_media":
                status = {"redirect": 302, "departed": 404}.get(case, 200)
                response = {"Content-Type": "image/jpeg", "Location": "https://unexpected.example/other"}
                response["Cache-Control"] = "public" if case == "cached_media" else "private, no-store"
                body = (BUNDLE / image["path"]).read_bytes()
                if case == "bad_media":
                    body = body[:-1]
            self.reply = SimpleNamespace(status=status, getheader=response.get, read=BytesIO(body).read)

        def getresponse(self):
            return self.reply

        def close(self):
            pass

    monkeypatch.setattr(delivery, "HTTPSConnection", RoomConnection)
    reader = delivery.HolodeckReader("https://holodeck.example/holodeck/", {
        "home_session": "h" * 43, "holodeck_session": "a" * 40,
    })
    if error:
        with pytest.raises(ValueError, match=error):
            reader.verify(observation, selected["revision"], room_id)
    else:
        report = reader.verify(observation, selected["revision"], room_id)
        assert report["room_id"] == room_id and report["original_sha256"] == image["sha256"]
        assert report["authorized_room_read_verified"] and report["anonymous_room_and_media_denied"]
    assert len(requests) == requests_expected


def test_room_session_file_must_be_private_and_validate_both_credentials(tmp_path):
    path = tmp_path / "session.json"
    path.write_text(json.dumps({"home_session": "h" * 43, "holodeck_session": "a" * 40}), encoding="utf-8")
    path.chmod(0o644)
    with pytest.raises(ValueError, match="session file must be private"):
        delivery.read_private_session_file(path, 1024)
    path.chmod(0o600)
    sessions = json.loads(delivery.read_private_session_file(path, 1024))
    sessions["holodeck_session"] = "wrong; injected=value"
    with pytest.raises(ValueError, match="Invalid session values"):
        delivery.HolodeckReader("https://holodeck.example/holodeck", sessions)
