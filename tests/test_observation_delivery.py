from hashlib import sha256
from io import BytesIO
import json
from types import SimpleNamespace

import pytest

from dev_tools import verify_observation_delivery as delivery
from dev_tools.export_pi_observation import export_pi_observation
from tests.test_observation_archive import BUNDLE
from tests.test_observatory_node import save_frame
from web.observation_access import ObservationAccess
from web.observation_archive import create_archive_app


SESSION = "r" * 43
ROOT = "https://wanda.example/api/observatory/v1"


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
