"""
Camera factory module for creating camera instances.
"""
import logging
import subprocess
import os

try:
    import cv2
except ImportError:
    cv2 = None

from .base import AbstractCamera
from .pi_still import parse_still_mode
from .implementations.mock_camera import MockCamera
from .implementations.usb_camera import USBCamera
try:
    from .implementations.pi_camera import PiCamera
except ImportError:
    PiCamera = None

logger = logging.getLogger(__name__)

class CameraFactory:
    """Factory class for creating camera instances."""
    
    @staticmethod
    def _check_rpicam_camera():
        """Check for Raspberry Pi camera using rpicam-still command."""
        try:
            result = subprocess.run(['rpicam-still', '--list-cameras'], 
                                  capture_output=True, text=True, timeout=10)
            if result.returncode == 0 and 'imx477' in result.stdout.lower():
                logger.info("Raspberry Pi camera detected via rpicam-still")
                return True
        except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
            pass
        return False
    
    @staticmethod
    def create_camera() -> AbstractCamera:
        """Create a camera instance based on available hardware.
        
        Returns:
            AbstractCamera: A camera instance
            
        Raises:
            Exception: If camera initialization fails
        """
        index = os.environ.get("WANDA_CAMERA_INDEX")
        pi_id = os.environ.get("WANDA_PI_CAMERA_ID")
        pi_mode = parse_still_mode(os.environ.get("WANDA_PI_STILL_MODE"))
        mock = os.environ.get("MOCK_CAMERA") == "1"
        if pi_id is not None or pi_mode is not None:
            if index is not None or mock:
                raise ValueError("Select only one camera backend: explicit Pi settings, WANDA_CAMERA_INDEX or MOCK_CAMERA")
            if PiCamera is None:
                raise RuntimeError("Raspberry Pi camera system bindings are not available")
            options = {"camera_id": pi_id} if pi_id is not None else {}
            if pi_mode is not None:
                options["still_mode"] = pi_mode
            return PiCamera(**options)
        if mock:
            return MockCamera(use_webcam=False)

        if index is not None:
            if not index.isascii() or not index.isdecimal():
                raise ValueError("WANDA_CAMERA_INDEX must be a non-negative integer")
            return USBCamera(device_index=int(index))

        try:
            # First try to detect Raspberry Pi camera
            try:
                import picamera2
                if PiCamera is None:
                    raise ImportError("PiCamera system bindings are not installed")
                logger.info("Raspberry Pi camera detected")
                return PiCamera()
            except (ImportError, ModuleNotFoundError):
                logger.info("Raspberry Pi camera not available via picamera2")
                
                # Fallback: try using rpicam-still command
                if PiCamera is not None and CameraFactory._check_rpicam_camera():
                    try:
                        logger.info("Raspberry Pi camera detected via rpicam-still, attempting PiCamera initialization")
                        return PiCamera()
                    except Exception as e:
                        logger.warning(f"PiCamera initialization failed despite camera detection: {e}")
            
            # Then try to detect USB camera
            try:
                if cv2 is None:
                    raise ImportError("cv2 not available")
                cap = cv2.VideoCapture(0)
                try:
                    detected = cap.isOpened() and cap.read()[0]
                finally:
                    cap.release()
                if detected:
                    logger.info("USB camera detected")
                    return USBCamera()
            except Exception as e:
                logger.warning(f"USB camera detection failed: {str(e)}")
            
            # If no real camera is available, use mock camera
            logger.info("No real camera detected, using mock camera")
            return MockCamera()
            
        except Exception as e:
            raise Exception(f"Failed to initialize camera: {str(e)}")
