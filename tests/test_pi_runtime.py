import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import camera.factory as camera_factory
from dev_tools import check_pi_runtime
from tests.test_pi_still_evidence import stub_pi_camera


@pytest.fixture
def selectable_pi(tmp_path, monkeypatch):
    backend = stub_pi_camera(monkeypatch)
    driver = sys.modules["picamera2"].Picamera2
    driver.global_camera_info.return_value = [
        {"Id": "/fixture/csi-1", "Model": "imx477", "Num": 1},
        {"Id": "/fixture/csi-0", "Model": "imx477", "Num": 0},
    ]
    driver.return_value.camera.id = "/fixture/csi-0"
    driver.return_value.create_still_configuration.return_value = {}
    camera = backend(str(tmp_path), camera_id="/fixture/csi-0")
    camera.configure = Mock()
    return camera, driver


def test_pi_selects_by_libcamera_id_even_when_models_match_and_numbers_are_reordered(selectable_pi):
    camera, driver = selectable_pi
    camera.initialize()

    assert camera.opened_camera_id == "/fixture/csi-0"
    driver.assert_called_once_with(camera_num=1, tuning=driver.load_tuning_file.return_value)


def test_missing_and_duplicate_pi_ids_refuse_before_open(selectable_pi):
    camera, driver = selectable_pi
    camera.selected_camera_id = "/fixture/missing"
    with pytest.raises(ValueError, match="not found exactly once"):
        camera.initialize()
    duplicate = driver.global_camera_info.return_value[1]
    driver.global_camera_info.return_value.append(duplicate)
    camera.selected_camera_id = duplicate["Id"]
    with pytest.raises(ValueError, match="not found exactly once"):
        camera.initialize()
    driver.assert_not_called()


def test_pi_releases_a_camera_opened_at_the_wrong_id(selectable_pi):
    camera, driver = selectable_pi
    driver.return_value.camera.id = "/fixture/csi-1"
    with pytest.raises(RuntimeError, match="different camera"):
        camera.initialize()
    driver.return_value.close.assert_called_once_with()
    assert camera.opened_camera_id is None


def test_application_uses_explicit_pi_selection_and_refuses_mock_fallback(monkeypatch):
    fake_pi = Mock()
    monkeypatch.setattr(camera_factory, "PiCamera", fake_pi)
    monkeypatch.setenv("WANDA_PI_CAMERA_ID", "/fixture/csi-0")
    monkeypatch.delenv("MOCK_CAMERA", raising=False)
    monkeypatch.delenv("WANDA_CAMERA_INDEX", raising=False)
    assert camera_factory.CameraFactory.create_camera() is fake_pi.return_value
    fake_pi.assert_called_once_with(camera_id="/fixture/csi-0")

    monkeypatch.setenv("WANDA_CAMERA_INDEX", "0")
    with pytest.raises(ValueError, match="Select only one"):
        camera_factory.CameraFactory.create_camera()
    monkeypatch.delenv("WANDA_CAMERA_INDEX")
    monkeypatch.setattr(camera_factory, "PiCamera", None)
    with pytest.raises(RuntimeError, match="system bindings"):
        camera_factory.CameraFactory.create_camera()


def test_runtime_reports_shadowed_binary_and_missing_web_module(tmp_path, monkeypatch):
    system = tmp_path / "usr/lib/python3/dist-packages"
    system.mkdir(parents=True)
    shadow = tmp_path / "venv-numpy.py"
    shadow.touch()
    for module in check_pi_runtime.CAMERA_MODULES + check_pi_runtime.NODE_MODULES:
        (system / (module + ".py")).touch()
    monkeypatch.setattr(check_pi_runtime, "SYSTEM_PACKAGES", system)

    def load(name):
        if name == "flask_socketio":
            raise ImportError("web dependency unavailable")
        return SimpleNamespace(__file__=str(shadow if name == "numpy" else system / (name + ".py")))

    monkeypatch.setattr(check_pi_runtime, "import_module", load)
    report = check_pi_runtime.report_runtime(include_node=True)
    assert not report["system_imports_pass"]
    assert report["imports"]["cv2"]["system_package"]
    assert report["imports"]["numpy"] == {"origin": str(shadow), "system_package": False}
    assert report["imports"]["flask_socketio"]["error"] == "web dependency unavailable"
    assert "flask_socketio" not in check_pi_runtime.report_runtime(include_node=False)["imports"]
