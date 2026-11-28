import hashlib
import json
from pathlib import Path

import cv2
import numpy as np
import pytest

import config
from dev_tools.wanda_observation import PREFIX, create_fixture, export_baseline


BUNDLE = Path(__file__).resolve().parents[1] / "fixtures/observations/fixed-night-v1"


@pytest.fixture(autouse=True)
def simulated_node(monkeypatch):
    monkeypatch.setattr(config, "LOCAL_MODE", True)
    monkeypatch.setenv("MOCK_MOUNT", "1")


def read_bundle(root):
    status, latest, preview = (
        json.loads((root / f"{name}.json").read_text())
        for name in ("status", "latest", "preview")
    )
    references = [latest["image"], *(frame["image"] for frame in preview["frames"])]
    for image in references:
        contents = (root / image["path"]).read_bytes()
        assert hashlib.sha256(contents).hexdigest() == image["sha256"]
        assert len(contents) == image["byte_count"]
        pixels = cv2.imdecode(np.frombuffer(contents, dtype=np.uint8), cv2.IMREAD_COLOR)
        assert pixels.shape[:2] == (image["height_px"], image["width_px"])
        del image["sha256"], image["byte_count"]
    return status, latest, preview


def test_export_replays_pinned_fixed_camera_session(tmp_path):
    output = tmp_path / "generated"
    export_baseline(output)
    status, observation, preview = read_bundle(output)
    assert (status, observation, preview) == read_bundle(BUNDLE)
    assert status["session"] == {
        "id": "fixed-night-baseline", "state": "completed", "completed_images": 2, "total_images": 2,
    }
    assert status["latest_capture_id"] == observation["capture_id"] == "wanda-fixture-01-000002"
    assert status["node_id"] == observation["node_id"] == preview["node_id"]
    assert observation["provenance"]["kind"] == preview["provenance"] == "simulated"
    assert observation["orientation"]["sky_solution"] is None
    assert observation["exposure_us"] == 100_000
    assert observation["analogue_gain"] == 2.0
    assert [frame["offset_ms"] for frame in preview["frames"]] == [0, 250, 500]
    assert preview["duration_ms"] == 750
    assert len({(output / frame["image"]["path"]).read_bytes() for frame in preview["frames"]}) == 3


def test_capture_replay_does_not_replace_latest_or_create_another_image(tmp_path):
    wanda, app = create_fixture(tmp_path)
    try:
        client = app.test_client()
        assert client.get(PREFIX + "/latest").status_code == 404
        assert client.get(PREFIX + "/media/unknown.jpg").status_code == 404
        assert client.post("/api/session/start", json={}).status_code == 404
        assert client.post(PREFIX + "/capture", json={"request_id": ".."}).status_code == 400
        route = PREFIX + "/capture"
        first = client.post(route, json={"request_id": "holodeck-01"})
        second = client.post(route, json={"request_id": "holodeck-02"})
        replay = client.post(route, json={"request_id": "holodeck-01"})
        assert first.status_code == second.status_code == 201
        assert replay.status_code == 200
        assert replay.get_json() == first.get_json()
        assert second.get_json() == client.get(PREFIX + "/latest").get_json()
        assert second.get_json()["data"]["capture_id"] == "wanda-fixture-01-000002"
        assert len(list(tmp_path.glob("capture_*.jpg"))) == 2
        image = first.get_json()["data"]["image"]
        with client.get(PREFIX + "/" + image["path"]) as jpeg:
            assert jpeg.content_type == image["mime_type"]
            assert hashlib.sha256(jpeg.get_data()).hexdigest() == image["sha256"]
    finally:
        wanda.cleanup()
