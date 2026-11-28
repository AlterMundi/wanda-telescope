from hashlib import sha256
import json
from pathlib import Path
import shutil

import cv2
import numpy as np
import pytest

from camera.pi_still import save_still_evidence
from dev_tools.export_pi_observation import export_pi_observation
from utils.observation import OBSERVATORY_PREFIX, manifest_bytes
from web.observation_access import ObservationAccess
from web.observation_archive import REVISION_HEADER, create_archive_app


BUNDLE = Path(__file__).resolve().parents[1] / "fixtures/observations/fixed-night-v1"


def test_archive_auth_covers_manifest_media_and_ranges_without_assuming_live_status(tmp_path):
    bundle = shutil.copytree(BUNDLE, tmp_path / "archive")
    manifest = (bundle / "latest.json").read_bytes()
    observation = json.loads(manifest)
    revision = sha256(manifest).hexdigest()
    image = observation["image"]
    image_path = bundle / image["path"]
    expected = image_path.read_bytes()
    active = {"reader"}

    def authorize(request, node, operation):
        actor = request.headers.get("X-Test-Identity")
        if actor not in active:
            return ObservationAccess(actor)
        return ObservationAccess(actor, node == observation["node_id"] and operation == "read")

    client = create_archive_app(
        bundle, node_id=observation["node_id"], revision=revision, authorize=authorize,
    ).test_client()

    def get(path, actor=None, **extra_headers):
        if actor:
            extra_headers["X-Test-Identity"] = actor
        response = client.get(OBSERVATORY_PREFIX + path, headers=extra_headers)
        assert response.headers["Cache-Control"] == "private, no-store"
        return response

    path = "/" + image["path"]
    for resource in ("/status", "/latest", "/latest.json", path):
        assert get(resource).status_code == 401
        denied = get(resource, "other", Range="bytes=0-5")
        assert denied.status_code == 403
        assert "ETag" not in denied.headers and "Content-Range" not in denied.headers

    status = get("/status", "reader")
    assert status.headers[REVISION_HEADER] == revision
    state = status.get_json()["data"]
    assert state["availability"] == "archived" and state["camera_ready"] is False
    assert state["observation_revision"] == revision
    assert state["mode"] == "fixture"
    assert get("/latest", "reader").get_json()["data"] == observation
    pinned = {REVISION_HEADER: revision}
    document = get("/latest.json", "reader", **pinned)
    assert document.data == manifest and document.headers[REVISION_HEADER] == revision
    assert get(path, "reader").data == expected
    ranged = get(path, "reader", Range="bytes=0-5", **pinned)
    assert ranged.status_code == 206 and ranged.data == expected[:6]
    assert ranged.headers[REVISION_HEADER] == revision
    assert ranged.headers["ETag"] == f'"{image["sha256"]}"'
    conditional = get(path, "reader", **{"If-None-Match": ranged.headers["ETag"], **pinned})
    assert conditional.status_code == 304 and conditional.headers[REVISION_HEADER] == revision
    bad = get("/latest.json", "reader", **{REVISION_HEADER: revision + ", " + revision})
    assert bad.status_code == 400 and bad.get_json()["code"] == "BAD_OBSERVATION_REVISION"
    stale = get(path, "reader", Range="bytes=0-5", **{REVISION_HEADER: "0" * 64})
    assert stale.status_code == 409 and stale.get_json()["code"] == "OBSERVATION_CHANGED"
    assert REVISION_HEADER not in stale.headers and "ETag" not in stale.headers
    assert get("/preview", "reader").status_code == 404
    assert get("/capture", "reader").status_code == 404
    assert client.post(OBSERVATORY_PREFIX + "/capture", headers={"X-Test-Identity": "reader"}).status_code == 404

    image_path.write_bytes(b"on-disk change")
    assert get(path, "reader").data == expected
    active.clear()
    revoked = get(path, "reader", **{"If-None-Match": f'"{image["sha256"]}"', REVISION_HEADER: "0" * 64})
    assert revoked.status_code == 403 and REVISION_HEADER not in revoked.headers


def test_archive_refuses_wrong_revision_node_and_image(tmp_path):
    bundle = shutil.copytree(BUNDLE, tmp_path / "archive")
    manifest = (bundle / "latest.json").read_bytes()
    observation = json.loads(manifest)
    revision = sha256(manifest).hexdigest()

    def create(node=observation["node_id"], selected=revision):
        return create_archive_app(
            bundle, node_id=node, revision=selected, authorize=lambda *_: ObservationAccess(None),
        )

    with pytest.raises(ValueError, match="selected revision"):
        create(selected="0" * 64)
    with pytest.raises(ValueError, match="selected node"):
        create(node="other")
    image_path = bundle / observation["image"]["path"]
    image_path.write_bytes(bytes(image_path.stat().st_size))
    with pytest.raises(ValueError, match="JPEG does not match"):
        create()

    traversal = {**observation, "image": {**observation["image"], "path": "../capture.jpg"}}
    changed = manifest_bytes(traversal)
    (bundle / "latest.json").write_bytes(changed)
    with pytest.raises(ValueError, match="JPEG reference"):
        create(selected=sha256(changed).hexdigest())


def test_exported_pi_archive_keeps_recorded_mode_under_authorization(tmp_path):
    jpeg = tmp_path / "selected.jpg"
    recording = np.zeros((8, 12, 3), dtype=np.uint8)
    save_still_evidence(jpeg, recording, {}, "2025-01-01T00:00:01Z", {})
    source = {"kind": "physical", "sensor": "test", "lens": "test", "clock_source": "test"}
    bundle = tmp_path / "bundle"
    observation = export_pi_observation(jpeg, bundle, node_id="wanda-pi-test", source=source)
    revision = sha256((bundle / "latest.json").read_bytes()).hexdigest()

    def authorize(request, node, operation):
        return ObservationAccess("user:test", node == "wanda-pi-test" and operation == "read")

    client = create_archive_app(bundle, node_id="wanda-pi-test", revision=revision, authorize=authorize).test_client()
    status = client.get(OBSERVATORY_PREFIX + "/status").get_json()["data"]
    assert status["mode"] == "recorded" and status["availability"] == "archived"
    response = client.get(OBSERVATORY_PREFIX + "/latest").get_json()["data"]
    assert response == observation and response["started_at_utc"] is None
    media = client.get(OBSERVATORY_PREFIX + "/" + response["image"]["path"]).data
    assert np.array_equal(cv2.imdecode(np.frombuffer(media, dtype=np.uint8), cv2.IMREAD_COLOR), recording)
