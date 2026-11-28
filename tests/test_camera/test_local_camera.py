from unittest.mock import Mock, patch

import numpy as np

import config
from camera.factory import CameraFactory
from camera.implementations.mock_camera import MockCamera
from camera.implementations.usb_camera import USBCamera, cv2
from main import initialize_camera
from web.app import WandaApp


def test_mock_mode_does_not_open_a_device(monkeypatch):
    monkeypatch.setenv("MOCK_CAMERA", "1")
    with patch.object(cv2, "VideoCapture") as open_camera:
        assert isinstance(CameraFactory.create_camera(), MockCamera)
        open_camera.assert_not_called()


def test_mac_uses_selected_camera_index_without_linux_properties(monkeypatch):
    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setenv("WANDA_CAMERA_INDEX", "1")
    device = Mock()
    device.read.return_value = (True, Mock())
    with patch.object(cv2, "VideoCapture", return_value=device) as open_camera:
        camera = CameraFactory.create_camera()
        assert isinstance(camera, USBCamera)
        camera.initialize()
        camera.set_exposure_us(20000, 2.0)
        assert camera.supports_manual_controls is False
        open_camera.assert_called_once_with(1, cv2.CAP_AVFOUNDATION)
        device.set.assert_not_called()


def test_failed_usb_write_reports_capture_failure(tmp_path):
    camera = USBCamera(capture_dir=tmp_path)
    with patch.object(camera, "capture_array", return_value=Mock()), patch.object(
        cv2, "imwrite", return_value=False
    ):
        assert camera.capture_still() is False
        assert "Could not write" in camera.capture_status


def test_mac_usb_preview_and_gallery_use_the_same_unmirrored_frame(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "LOCAL_MODE", True)
    monkeypatch.setenv("MOCK_MOUNT", "1")
    monkeypatch.delenv("MOCK_CAMERA", raising=False)
    monkeypatch.setenv("WANDA_CAMERA_INDEX", "1")
    monkeypatch.setenv("WANDA_CAPTURE_DIR", str(tmp_path))

    frame = np.zeros((64, 128, 3), dtype=np.uint8)
    frame[:, :64] = (255, 0, 0)
    frame[:, 64:] = (0, 0, 255)
    device = Mock()
    device.read.return_value = (True, frame)
    with patch("sys.platform", "darwin"), patch.object(cv2, "VideoCapture", return_value=device):
        camera = initialize_camera()
    assert isinstance(camera, USBCamera)

    app = WandaApp(camera=camera)
    try:
        client = app.app.test_client()
        status = client.get("/api/camera/status").get_json()["data"]
        assert status["source"] == "usb"
        assert status["supports_manual_controls"] is False

        with client.get("/video_feed", buffered=False) as stream:
            assert stream.status_code == 200
            assert stream.mimetype == "multipart/x-mixed-replace"
            part = next(iter(stream.response))
            preview_jpeg = part.split(b"\r\n\r\n", 1)[1].removesuffix(b"\r\n")

            capture = app.app.test_client().post("/api/camera/capture")
            assert capture.status_code == 200

        files = client.get("/api/captures").get_json()["data"]["files"]
        assert files == ["capture_0001.jpg"]
        with client.get(f"/api/captures/{files[0]}") as saved:
            assert saved.status_code == 200
            assert saved.mimetype == "image/jpeg"
            saved_jpeg = saved.data

        for jpeg in (preview_jpeg, saved_jpeg):
            image = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
            assert image is not None and image.shape == frame.shape
            assert image[32, 16, 0] > 240 and image[32, 16, 2] < 16
            assert image[32, 112, 2] > 240 and image[32, 112, 0] < 16
    finally:
        app.cleanup()
    device.release.assert_called_once_with()
