from unittest.mock import Mock, patch

from camera.factory import CameraFactory
from camera.implementations.mock_camera import MockCamera
from camera.implementations.usb_camera import USBCamera, cv2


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
