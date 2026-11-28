import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import camera.factory as camera_factory
from camera.pi_still import PiStillModeMismatch, parse_still_mode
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


@pytest.mark.parametrize("value", ["", "000:990:10", "1332x990:10", "0:990:10", "1332:990:10:P"])
def test_still_mode_selection_uses_three_positive_decimal_fields(value):
    with pytest.raises(ValueError, match="WIDTH:HEIGHT:BIT_DEPTH"):
        parse_still_mode(value)


def test_application_selects_pi_for_still_mode_even_without_an_explicit_device(monkeypatch):
    fake_pi = Mock()
    monkeypatch.setattr(camera_factory, "PiCamera", fake_pi)
    monkeypatch.setenv("WANDA_PI_STILL_MODE", "1332:990:10")
    for name in ("WANDA_PI_CAMERA_ID", "WANDA_CAMERA_INDEX", "MOCK_CAMERA"):
        monkeypatch.delenv(name, raising=False)
    assert camera_factory.CameraFactory.create_camera() is fake_pi.return_value
    fake_pi.assert_called_once_with(still_mode=(1332, 990, 10))

    monkeypatch.setenv("MOCK_CAMERA", "1")
    with pytest.raises(ValueError, match="Select only one camera backend"):
        camera_factory.CameraFactory.create_camera()


@pytest.mark.parametrize("failure", ["unadvertised", "ambiguous", "negotiated"])
def test_pi_releases_the_driver_when_the_selected_mode_is_unavailable(selectable_pi, failure):
    camera, driver = selectable_pi
    camera.selected_still_mode = (1332, 990, 10)
    hardware = driver.return_value
    advertised = {"size": (1332, 990), "bit_depth": 10, "crop_limits": (696, 528, 2664, 1980), "fps": 120.05}
    hardware.sensor_modes = [advertised]
    hardware.camera_configuration.return_value = {"sensor": {"output_size": (2028, 1520), "bit_depth": 12}}
    if failure == "unadvertised":
        hardware.sensor_modes = []
    elif failure == "ambiguous":
        hardware.sensor_modes.append({**advertised, "fps": 40})

    with pytest.raises(PiStillModeMismatch, match="selected"):
        camera.initialize()
    hardware.capture_request.assert_not_called()
    hardware.close.assert_called_once_with()
    assert camera.camera is None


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
