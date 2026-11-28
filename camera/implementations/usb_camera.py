"""
USB Camera implementation using OpenCV.
"""
import cv2
import numpy as np
import math
import logging
import sys
import threading
import time
from typing import Tuple, Optional, Any, Dict

from ..base import AbstractCamera

# Handle different OpenCV versions for VideoWriter_fourcc
fourcc = getattr(cv2, 'VideoWriter_fourcc', lambda *args: 0x7634706d)

logger = logging.getLogger(__name__)

class USBCamera(AbstractCamera):
    """USB camera implementation using OpenCV."""
    
    source = "usb"
    supports_raw = False

    def __init__(self, capture_dir=None, *, device_index=0):
        """Initialize the USB camera."""
        super().__init__()  # This will set self.started = False
        self.camera = None
        self.device_index = device_index
        self.supports_manual_controls = sys.platform != "darwin"
        self._capture_lock = threading.RLock()
        self.is_recording = False
        self.video_writer = None
        self.status = "USB camera initialized"
        self.exposure_us = 50000  # Default exposure time in microseconds (0.05s)
        self.gain = 4.0  # Default gain value (higher for better visibility)
        self.exposure_mode = "manual"  # Default exposure mode
        self.skip_frames = 0  # Number of frames to skip for performance
        self.performance_mode = "normal"  # Performance mode: normal, fast, fastest
        self.use_digital_gain = False  # Whether to use digital gain
        self.digital_gain = 1.0  # Digital gain value
        self.save_raw = False  # Whether to save raw images
        self.recording = False  # Whether currently recording
        self.capture_status = "Ready"  # Current capture status
        self.capture_dir = capture_dir if capture_dir else "captures"  # Directory for saved images
        
        # Hardware-specific state for restoration
        self._original_hardware_state = None
        
        logger.info("USB camera instance created")
    
    def save_original_state(self):
        """Save the current camera state as the original state to restore on exit."""
        super().save_original_state()
        
        # Save hardware-specific state
        if self.supports_manual_controls and self.camera and self.camera.isOpened():
            try:
                self._original_hardware_state = {
                    'brightness': self.camera.get(cv2.CAP_PROP_BRIGHTNESS),
                    'exposure_mode': self.camera.get(cv2.CAP_PROP_AUTO_EXPOSURE),
                    'gain': self.camera.get(cv2.CAP_PROP_GAIN),
                    'exposure': self.camera.get(cv2.CAP_PROP_EXPOSURE)
                }
                logger.info("Saved original USB camera hardware state")
            except Exception as e:
                logger.warning(f"Could not save original hardware state: {e}")
                self._original_hardware_state = None
    
    def restore_original_state(self):
        """Restore the camera to its original state."""
        super().restore_original_state()
        
        # Restore hardware-specific state
        if self.camera and self.camera.isOpened() and self._original_hardware_state:
            try:
                # Restore hardware settings
                self.camera.set(cv2.CAP_PROP_BRIGHTNESS, self._original_hardware_state['brightness'])
                self.camera.set(cv2.CAP_PROP_AUTO_EXPOSURE, self._original_hardware_state['exposure_mode'])
                self.camera.set(cv2.CAP_PROP_GAIN, self._original_hardware_state['gain'])
                self.camera.set(cv2.CAP_PROP_EXPOSURE, self._original_hardware_state['exposure'])
                
                logger.info("Restored original USB camera hardware state")
            except Exception as e:
                logger.warning(f"Could not restore original hardware state: {e}")
    
    def initialize(self):
        """Initialize the USB camera hardware."""
        logger.info("USB camera: initialize()")
        try:
            if self.supports_manual_controls:
                self.camera = cv2.VideoCapture(self.device_index)
            else:
                self.camera = cv2.VideoCapture(self.device_index, cv2.CAP_AVFOUNDATION)
            if not self.camera.isOpened():
                raise RuntimeError(f"Failed to open USB camera at index {self.device_index}")
            if not self.supports_manual_controls:
                ready, frame = self.camera.read()
                if not ready or frame is None:
                    raise RuntimeError(f"No video from USB camera at index {self.device_index}")
                self.status = "USB camera ready"
                return
            # Force MJPG format to get higher resolutions
            self.camera.set(cv2.CAP_PROP_FOURCC, fourcc('M','J','P','G'))
            # Force 1280x720 resolution
            self.camera.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
            self.camera.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
            
            # Set initial brightness for better visibility
            try:
                self.camera.set(cv2.CAP_PROP_BRIGHTNESS, 150)  # Higher brightness for better visibility
                logger.info("Set initial brightness to 150")
            except Exception as e:
                logger.warning(f"Could not set initial brightness: {e}")
            
            self.status = "USB camera ready"
        except Exception as e:
            if self.camera is not None:
                self.camera.release()
                self.camera = None
            self.status = f"USB camera error: {str(e)}"
            raise
    
    def configure(self, config=None, **kwargs):
        """Configure camera settings.
        
        Args:
            config: Optional configuration dictionary
            **kwargs: Additional configuration parameters
        """
        logger.info(f"USB camera: configure(config={config}, kwargs={kwargs})")
        if not self.camera:
            raise Exception("Camera not initialized")
        
        # Merge config and kwargs
        settings = {}
        if config:
            settings.update(config)
        settings.update(kwargs)
        
        for key, value in settings.items():
            if hasattr(cv2, key.upper()):
                try:
                    self.camera.set(getattr(cv2, key.upper()), value)
                    if key == 'gain':
                        self.gain = value
                    elif key == 'exposure':
                        self.exposure_us = value * 1000  # Convert ms to us
                except Exception as e:
                    logger.warning(f"Failed to configure {key} to {value}: {e}")
                    # Continue with other settings rather than failing completely
    
    def create_preview_configuration(self):
        """Create preview configuration."""
        return {
            'width': 1280,
            'height': 720,
            'fps': 30
        }
    
    def create_still_configuration(self):
        """Create still image configuration."""
        return {
            'width': 1920,
            'height': 1080,
            'format': 'jpg'
        }
    
    def create_video_configuration(self):
        """Create video configuration."""
        return {
            'width': 1280,
            'height': 720,
            'fps': 30,
            'format': 'mp4'
        }
    
    def set_controls(self, **kwargs):
        """Set camera controls."""
        logger.info(f"USB camera: set_controls({kwargs})")
        if not self.camera:
            raise Exception("Camera not initialized")

        for key, value in kwargs.items():
            if hasattr(cv2, key.upper()):
                try:
                    self.camera.set(getattr(cv2, key.upper()), value)
                    if key == 'gain':
                        self.gain = value
                    elif key == 'exposure':
                        self.exposure_us = value * 1000  # Convert ms to us
                except Exception as e:
                    logger.warning(f"Failed to set {key} to {value}: {e}")
                    # Continue with other controls rather than failing completely
    
    def start(self):
        """Start the camera."""
        logger.info("USB camera: start()")
        if not self.camera:
            self.initialize()
        self.started = True
        self.status = "USB camera started"
    
    def stop(self):
        """Stop the camera."""
        logger.info("USB camera: stop()")
        with self._capture_lock:
            if self.is_recording:
                self.stop_recording()
            if self.camera:
                self.camera.release()
                self.camera = None
            self.started = False
            self.status = "USB camera stopped"

    def start_recording(self, filename):
        """Start video recording."""
        logger.info(f"USB camera: start_recording({filename})")
        if not self.camera:
            raise Exception("Camera not initialized")
        
        config = self.create_video_configuration()
        fourcc_code = fourcc(*'mp4v')
        self.video_writer = cv2.VideoWriter(
            filename,
            fourcc_code,
            config['fps'],
            (config['width'], config['height'])
        )
        self.is_recording = True
        self.recording = True
        self.status = f"Recording to {filename}"
    
    def stop_recording(self):
        """Stop video recording."""
        logger.info("USB camera: stop_recording()")
        if self.video_writer:
            self.video_writer.release()
            self.video_writer = None
        self.is_recording = False
        self.recording = False
        self.status = "Recording stopped"
    
    def capture_array(self):
        """Read one BGR frame, serialized across preview and capture requests."""
        with self._capture_lock:
            if not self.camera:
                raise RuntimeError("Camera not initialized")
            for _ in range(self.skip_frames):
                self.camera.grab()
            ret, frame = self.camera.read()
            if not ret or frame is None:
                raise RuntimeError("Failed to capture frame")
            if self.supports_manual_controls:
                frame = cv2.flip(frame, 1)
            if self.is_recording and self.video_writer:
                self.video_writer.write(frame)
            if self.use_digital_gain and self.digital_gain > 1.0:
                frame = np.clip(frame * self.digital_gain, 0, 255).astype(np.uint8)
            return frame

    def capture_file(self, filename):
        """Capture a JPEG and report write failures to the caller."""
        frame = self.capture_array()
        if not cv2.imwrite(filename, frame):
            raise OSError(f"Could not write {filename}")

    def cleanup(self):
        """Clean up camera resources."""
        logger.info("USB camera: cleanup()")
        self.stop()
        self.status = "USB camera cleaned up"
    
    def capture_image(self) -> Tuple[bool, Optional[Any]]:
        """Capture an image from the USB camera.

        Returns:
            Tuple[bool, Optional[Any]]: Success status and image data if successful
        """
        if not self.is_connected:
            return False, None
        try:
            # Implementation will go here
            return False, None
        except Exception as e:
            return False, None
    
    def start_preview(self) -> bool:
        """Start the camera preview."""
        if not self.is_connected:
            return False
        try:
            # Implementation will go here
            return True
        except:
            return False
    
    def stop_preview(self) -> None:
        """Stop the camera preview."""
        if self.is_recording:
            self.stop_recording()
    
    @property
    def is_connected(self) -> bool:
        """Check if camera is connected and initialized."""
        return self.camera is not None and self.camera.isOpened()
    
    def us_to_shutter_string(self, us):
        """Convert microseconds to a human-readable shutter speed string.

        Args:
            us: Exposure time in microseconds

        Returns:
            str: Human-readable shutter speed (e.g., "1/1000" or "0.5s")
        """
        seconds = us / 1000000.0
        if seconds >= 0.1:  # 0.1 second or longer - show as decimal seconds
            return f"{seconds:.1f}s"
        else:
            return f"1/{int(1.0/seconds)}"
    
    def gain_to_iso(self, gain):
        """Convert gain value to ISO equivalent.
        
        Args:
            gain: Camera gain value
            
        Returns:
            int: Approximate ISO value
        """
        # Simple linear mapping from gain to ISO
        # This is an approximation and may need adjustment based on the camera
        return int(gain * 100)
    
    def iso_to_gain(self, iso):
        """Convert ISO value to gain.
        
        Args:
            iso: ISO value
            
        Returns:
            float: Camera gain value
        """
        return iso / 100.0
    
    def slider_to_us(self, slider_value):
        """Convert slider value to microseconds.
        
        Args:
            slider_value: Slider value (0-1000)
            
        Returns:
            int: Exposure time in microseconds
        """
        min_us = 100
        max_us = 200_000_000
        log_range = math.log(max_us / min_us)
        return int(min_us * math.exp(slider_value * log_range / 1000))
    
    def get_exposure_seconds(self):
        """Get the current exposure time in seconds.
        
        Returns:
            float: Exposure time in seconds
        """
        return self.exposure_us / 1000000.0
    
    def get_exposure_us(self):
        """Get the current exposure time in microseconds.
        
        Returns:
            int: Exposure time in microseconds
        """
        return self.exposure_us
    
    def set_exposure_us(self, us, gain=None):
        """Set the exposure time in microseconds.
        
        Args:
            us: Exposure time in microseconds
        """
        if not self.camera:
            raise Exception("Camera not initialized")
        if self.supports_manual_controls:
            self.exposure_us = us
            if gain is not None:
                self.gain = gain
            self.camera.set(cv2.CAP_PROP_EXPOSURE, us / 1000)
    
    def set_performance_mode(self, mode):
        """Set the performance mode.
        
        Args:
            mode: Performance mode ('normal', 'fast', 'fastest')
        """
        self.performance_mode = mode
        if mode == 'normal':
            self.skip_frames = 0
        elif mode == 'fast':
            self.skip_frames = 1
        elif mode == 'fastest':
            self.skip_frames = 2
        else:
            logger.warning(f"Unknown performance mode: {mode}, using normal")
            self.skip_frames = 0
    
    def update_camera_settings(self):
        """Update camera settings based on current values."""
        if not self.camera:
            raise Exception("Camera not initialized")
        
        self.use_digital_gain = self.night_vision_mode
        self.digital_gain = self.night_vision_intensity if self.night_vision_mode else 1.0
        if not self.supports_manual_controls:
            return

        # Try multiple approaches for exposure control
        exposure_set = False
        
        # Approach 1: Try manual exposure mode
        try:
            self.camera.set(cv2.CAP_PROP_AUTO_EXPOSURE, 1)  # 1 = manual mode
            exposure_ms = self.exposure_us / 1000
            self.camera.set(cv2.CAP_PROP_EXPOSURE, exposure_ms)
            logger.info(f"Set manual exposure to {exposure_ms}ms ({self.exposure_us}us)")
            exposure_set = True
        except Exception as e:
            logger.warning(f"Manual exposure failed: {e}")
        
        # Approach 2: If manual fails, try auto-exposure with brightness control
        if not exposure_set:
            try:
                self.camera.set(cv2.CAP_PROP_AUTO_EXPOSURE, 0)  # 0 = auto mode
                # Use brightness to control exposure indirectly
                brightness = min(255, max(0, int(self.gain * 50)))  # Scale gain to brightness
                self.camera.set(cv2.CAP_PROP_BRIGHTNESS, brightness)
                logger.info(f"Set auto-exposure with brightness {brightness}")
                exposure_set = True
            except Exception as e:
                logger.warning(f"Auto-exposure with brightness failed: {e}")
        
        # Update gain - try multiple approaches
        gain_set = False
        
        # Approach 1: Try direct gain setting
        try:
            self.camera.set(cv2.CAP_PROP_GAIN, self.gain)
            logger.info(f"Set gain to {self.gain}")
            gain_set = True
        except Exception as e:
            logger.warning(f"Direct gain setting failed: {e}")
        
        # Approach 2: If direct gain fails, use brightness as proxy
        if not gain_set:
            try:
                brightness = min(255, max(0, int(self.gain * 50)))
                self.camera.set(cv2.CAP_PROP_BRIGHTNESS, brightness)
                logger.info(f"Set brightness to {brightness} (proxy for gain {self.gain})")
                gain_set = True
            except Exception as e:
                logger.warning(f"Brightness setting failed: {e}")
        
        # Verify settings were applied (for debugging)
        try:
            actual_exposure = self.camera.get(cv2.CAP_PROP_EXPOSURE)
            actual_gain = self.camera.get(cv2.CAP_PROP_GAIN)
            actual_brightness = self.camera.get(cv2.CAP_PROP_BRIGHTNESS)
            logger.info(f"Actual camera settings - exposure: {actual_exposure}ms, gain: {actual_gain}, brightness: {actual_brightness}")
        except Exception as e:
            logger.warning(f"Could not read back camera settings: {e}")
    
    def get_frame(self):
        """Get a frame as JPEG data.
        
        Returns:
            bytes: JPEG-encoded frame data
        """
        try:
            frame = self.capture_array()
            if frame is not None:
                success, jpeg = cv2.imencode('.jpg', frame)
                if success:
                    return jpeg.tobytes()
        except Exception as e:
            logger.error(f"Error getting frame: {e}")
        return None
    
    def capture_still(self):
        """Capture a still image.
        
        Returns:
            bool: True if capture was successful
        """
        try:
            with self._capture_lock:
                self.capture_status = "Capturing..."
                self.capture_file(self.get_next_capture_filename())
                self.capture_status = "Capture complete"
            return True
        except Exception as e:
            self.capture_status = f"Capture failed: {str(e)}"
            logger.error(f"Error capturing still: {e}")
            return False
    
    def start_video(self):
        """Start video recording.
        
        Returns:
            bool: True if recording started successfully
        """
        try:
            filename = f"{self.capture_dir}/video_{int(time.time())}.mp4"
            self.start_recording(filename)
            return True
        except Exception as e:
            logger.error(f"Error starting video: {e}")
            return False
    
    def stop_video(self):
        """Stop video recording.
        
        Returns:
            bool: True if recording stopped successfully
        """
        try:
            self.stop_recording()
            return True
        except Exception as e:
            logger.error(f"Error stopping video: {e}")
            return False
