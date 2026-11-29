"""
Raspberry Pi camera implementation using picamera2.
"""
import logging
import math
import time
import os
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import RLock
import cv2
import libcamera
import numpy as np
from picamera2 import Picamera2
from picamera2.encoders import H264Encoder
from picamera2.outputs import FileOutput
from ..base import AbstractCamera
from ..pi_still import (
    STILL_PRIVATE_PREFIX, PiStillBusy, PiStillModeMismatch, PiStillProfileMismatch, configured_still_mode, control_range, pixel_vector,
    positive_gain, positive_integer, read_completed_frame, save_still_evidence, select_focus_dioptres, still_imaging,
)

logger = logging.getLogger(__name__)


class PiCamera(AbstractCamera):
    """Raspberry Pi camera implementation using picamera2."""
    source = "pi"
    CAPTURE_MAX_ATTEMPTS = 3
    CAPTURE_RETRY_BACKOFF = 0.5  # seconds
    STILL_AWB_SETTLE_SECONDS = 0.5
    
    def __init__(self, capture_dir=None, *, camera_id=None, still_mode=None):
        """Initialize the Pi camera."""
        super().__init__()
        if camera_id is not None and (not isinstance(camera_id, str) or not camera_id.strip()):
            raise ValueError("Select the exact nonempty libcamera camera ID")
        self.selected_camera_id = camera_id
        if still_mode is not None and pixel_vector(still_mode, 3) is None:
            raise ValueError("Select an exact Pi still sensor size and bit depth")
        self.selected_still_mode = tuple(still_mode) if still_mode is not None else None
        self._still_lock = RLock()
        self.camera = None
        self.is_recording = False
        self.video_encoder = None
        self.video_output = None
        self._frame_ceiling_us = None
        self._fixed_focus_dioptres = None
        self._original_hardware_state = None
        self.status = "Pi camera initialized"

        # Camera settings attributes (needed by web app)
        self.exposure_us = 100000  # Default exposure time in microseconds
        self.gain = 1.0  # Default gain value
        self.use_digital_gain = False  # Whether to use digital gain
        self.digital_gain = 1.0  # Digital gain value
        self.save_raw = False  # Whether to save raw images
        self.recording = False  # Whether currently recording
        self.capture_status = "Ready"  # Current capture status
        self.capture_dir = capture_dir if capture_dir else "captures"  # Directory for saved images
        self.skip_frames = 0  # Performance setting
        self.exposure_mode = "manual"  # Exposure mode
        
        logger.info("Pi camera instance created")

    @property
    def sensor_model(self):
        """Return the model advertised by the opened Picamera2 instance."""
        if self.camera is None:
            return None
        model = self.camera.camera_properties.get("Model")
        return model.strip() if isinstance(model, str) and model.strip() else None

    @property
    def opened_camera_id(self):
        """Return the libcamera ID of the opened device."""
        identifier = getattr(getattr(self.camera, "camera", None), "id", None)
        return identifier if isinstance(identifier, str) and identifier else None
    
    def save_original_state(self):
        """Save the current camera state as the original state to restore on exit."""
        super().save_original_state()
        
        # Save hardware-specific state for Pi camera
        if self.camera:
            try:
                # Get current camera controls
                controls = self.camera.camera_controls
                self._original_hardware_state = {
                    'controls': controls.copy() if controls else {},
                    'exposure_mode': getattr(self, 'exposure_mode', 'manual')
                }
                logger.info("Saved original Pi camera hardware state")
            except Exception as e:
                logger.warning(f"Could not save original hardware state: {e}")
                self._original_hardware_state = None
    
    def restore_original_state(self):
        """Restore the camera to its original state."""
        if self._original_hardware_state and 'exposure_mode' in self._original_hardware_state:
            self.exposure_mode = self._original_hardware_state['exposure_mode']
        super().restore_original_state()
        
        # Restore hardware-specific state for Pi camera
        if self.camera and self._original_hardware_state:
            try:
                # Restore original controls
                if 'controls' in self._original_hardware_state:
                    self.camera.set_controls(self._original_hardware_state['controls'])

                logger.info("Restored original Pi camera hardware state")
            except Exception as e:
                logger.warning(f"Could not restore original hardware state: {e}")
    
    def initialize(self):
        """Initialize the Pi camera hardware with optimized configuration."""
        logger.info("Pi camera: initialize()")
        max_retries = 3
        retry_delay = 2  # seconds

        for attempt in range(max_retries):
            try:
                # Check if any cameras are available
                camera_info = Picamera2.global_camera_info()
                if not camera_info:
                    error_msg = "No cameras detected by libcamera. Please check:\n"
                    error_msg += "1. Camera cable is properly connected to CSI port\n"
                    error_msg += "2. Camera cable is not damaged (try a different cable)\n"
                    error_msg += "3. Camera module is properly seated\n"
                    error_msg += "4. Power supply is adequate (use official Pi power supply)\n"
                    error_msg += "5. Run 'sudo reboot' if camera was recently connected"
                    raise Exception(error_msg)

                logger.info(f"Detected {len(camera_info)} camera(s)")
                index = 0
                options = {}
                if self.selected_camera_id is not None:
                    matches = [index for index, info in enumerate(camera_info) if info.get("Id") == self.selected_camera_id]
                    if len(matches) != 1:
                        raise ValueError("The selected libcamera camera ID was not found exactly once")
                    index = matches[0]
                    options["camera_num"] = index
                model = str(camera_info[index].get("Model", "")).casefold()
                tuning = None
                if model == "imx477":
                    try:
                        tuning = Picamera2.load_tuning_file("imx477_scientific.json")
                    except (OSError, RuntimeError, ValueError) as exc:
                        logger.warning("Using default IMX477 tuning after the scientific profile failed to load: %s", exc)
                if tuning is not None:
                    options["tuning"] = tuning
                self.camera = Picamera2(**options)
                if self.selected_camera_id is not None and self.opened_camera_id != self.selected_camera_id:
                    self.camera.close()
                    self.camera = None
                    raise RuntimeError("Picamera2 opened a different camera than the selected ID")
                logger.info("Opened Pi camera model %s with %s tuning", model or "unknown", "scientific" if tuning else "default")

                if self.selected_still_mode is None:
                    self.configure(self.camera.create_still_configuration(buffer_count=2))
                else:
                    try:
                        self._require_advertised_still_mode()
                        self.configure(self.create_still_configuration(buffer_count=2))
                        self._require_still_mode(self.camera.camera_configuration(), "negotiated")
                    except Exception:
                        self.cleanup()
                        raise

                # Create capture directory if it doesn't exist
                os.makedirs(self.capture_dir, exist_ok=True)

                self.status = "Pi camera ready"
                logger.info("Pi camera hardware initialized successfully")
                return  # Success!

            except IndexError as e:
                if attempt < max_retries - 1:
                    logger.warning(f"Camera initialization attempt {attempt + 1} failed with IndexError, retrying in {retry_delay}s...")
                    time.sleep(retry_delay)
                else:
                    self.status = f"Pi camera error: Hardware connection issue"
                    error_msg = f"Failed to initialize Pi camera after {max_retries} attempts.\n"
                    error_msg += "The camera hardware is not responding. Please check the physical connection."
                    logger.error(error_msg)
                    raise Exception(error_msg)

            except Exception as e:
                self.status = f"Pi camera error: {str(e)}"
                logger.error(f"Failed to initialize Pi camera hardware: {e}")
                raise

    def create_preview_configuration(self, main=None):
        """Create preview configuration."""
        if not main:
            # NOTE: picamera2 format naming is counterintuitive:
            # - "RGB888" outputs BGR bytes in memory (what OpenCV expects)
            # - "BGR888" outputs RGB bytes in memory (incompatible with OpenCV)
            # We use RGB888 so cv2.imencode receives BGR data without conversion.
            main = {"size": (1440, 1080), "format": "RGB888"}
        config = self.camera.create_preview_configuration(main=main)

        # Inject white balance controls for better color in preview
        try:
            controls = config.get("controls", {})
            controls.setdefault("AwbEnable", True)
            # Use Auto white balance for proper color correction
            controls.setdefault("AwbMode", libcamera.controls.AwbModeEnum.Auto)
            # Do NOT set ColourGains - let AWB determine optimal red/blue gains
            # Setting ColourGains to (1.0, 1.0) prevents AWB from compensating
            # for the IMX477's higher green sensitivity, especially in low light
            controls.setdefault("Saturation", 1.0)  # Normal saturation
            config["controls"] = controls
            logger.info("Applied AWB controls to preview config")
        except Exception as e:
            logger.warning(f"Could not set white balance controls on preview config: {e}")

        return config
    
    def _require_advertised_still_mode(self):
        width, height, depth = self.selected_still_mode
        matches = [mode for mode in self.camera.sensor_modes if (
            pixel_vector(mode.get("size"), 2) == [width, height] and mode.get("bit_depth") == depth
        )]
        if not matches:
            raise PiStillModeMismatch("The selected still mode is not advertised by this camera")
        first = matches[0]
        if any(mode.get(key) != first.get(key) for mode in matches[1:] for key in ("crop_limits", "fps")):
            raise PiStillModeMismatch("The advertised still modes have different crops or rates at the selected size and depth")

    def _require_still_mode(self, configuration, phase):
        if configured_still_mode(configuration) != self.selected_still_mode:
            raise PiStillModeMismatch(f"The {phase} still mode differs from the selected size and bit depth")

    def create_still_configuration(self, main=None, raw=None, *, buffer_count=None):
        """Create still image configuration."""
        if not main:
            # Picamera2 defaults to the selected sensor's native still dimensions.
            main = {"format": "RGB888"}
        config = {"main": main}
        if self.selected_still_mode is not None:
            width, height, depth = self.selected_still_mode
            config["sensor"] = {"output_size": (width, height), "bit_depth": depth}
            config["main"] = {"size": (width, height), **main}
        if raw is not None:
            config["raw"] = raw
        if buffer_count is not None:
            config["buffer_count"] = buffer_count
        return self.camera.create_still_configuration(**config)
    
    def create_video_configuration(self, main=None):
        """Create video configuration."""
        if not main:
            main = {"size": (1920, 1080), "format": "RGB888"}
        return self.camera.create_video_configuration(main=main)
    
    def configure(self, config, *, strict_controls=False, still_profile=None, focus_dioptres=None):
        """Configure camera settings."""
        logger.info(f"Pi camera: configure(config={config})")
        if not self.camera:
            raise Exception("Camera not initialized")
        
        self.camera.configure(config)
        timing = control_range((config.get("controls") or {}).get("FrameDurationLimits"))
        self._frame_ceiling_us = timing[1] if timing else None
        selected_focus = self._fixed_focus_dioptres if focus_dioptres is None else focus_dioptres
        if selected_focus is not None:
            try:
                self._apply_fixed_focus(selected_focus)
            except (RuntimeError, ValueError) as error:
                if focus_dioptres is None:
                    raise
                raise PiStillProfileMismatch("profile_unavailable", "The camera refused the protected focus position") from error
        if still_profile is not None:
            return self._apply_exposure_controls(still_profile)
        return self.update_camera_settings(strict=strict_controls)

    def select_fixed_focus(self, position):
        """Keep a selected driver-supported focus position across still configurations."""
        with self._still_lock:
            if self.camera is None or self.started:
                raise ValueError("Configure the stopped camera before selecting fixed focus")
            position = select_focus_dioptres(position)
            self._apply_fixed_focus(position)
            self._fixed_focus_dioptres = position

    def supports_fixed_focus(self, position):
        """Check the advertised controls without updating the lens."""
        supported = self.camera.camera_controls
        bounds = control_range(supported.get("LensPosition"), allow_signed=True)
        return "AfMode" in supported and bounds is not None and bounds[0] <= position <= bounds[1]

    def _apply_fixed_focus(self, position):
        if not self.supports_fixed_focus(position):
            raise ValueError("The camera does not advertise manual focus at the selected lens position")
        self.camera.set_controls({"AfMode": libcamera.controls.AfModeEnum.Manual, "LensPosition": position})
    
    def set_controls(self, controls):
        """Set camera controls."""
        logger.info(f"Pi camera: set_controls({controls})")
        if not self.camera:
            raise Exception("Camera not initialized")
        
        self.camera.set_controls(controls)
    
    def start(self):
        """Start the camera."""
        logger.info("Pi camera: start()")
        if not self.camera:
            self.initialize()
        
        # Configure for preview by default
        preview_config = self.create_preview_configuration()
        self.configure(preview_config)
        
        self.camera.start()
        self.started = True
        self.status = "Pi camera started"
        
        # Apply additional color correction after camera starts
        self.apply_color_correction()

    def stop(self):
        """Stop the camera."""
        logger.info("Pi camera: stop()")
        if self.is_recording:
            self.stop_recording()
        
        if self.camera and self.started:
            self.camera.stop()
            self.started = False
        self.status = "Pi camera stopped"
    
    def start_recording(self, encoder, filename):
        """Start video recording."""
        logger.info(f"Pi camera: start_recording({filename})")
        if not self.camera:
            raise Exception("Camera not initialized")
        
        try:
            # Stop current session and reconfigure for video
            if self.started:
                self.camera.stop()
            
            video_config = self.create_video_configuration()
            self.configure(video_config)
            self.camera.start()
            
            # Create encoder and output
            self.video_encoder = H264Encoder(bitrate=10000000)
            self.video_output = FileOutput(filename)
            
            # Start recording
            self.camera.start_recording(self.video_encoder, self.video_output)
            
            self.is_recording = True
            self.recording = True
            self.status = f"Recording to {filename}"
            logger.info(f"Started recording to {filename}")
        except Exception as e:
            self.status = f"Recording failed: {str(e)}"
            logger.error(f"Failed to start recording: {e}")
            raise
    
    def stop_recording(self):
        """Stop video recording."""
        logger.info("Pi camera: stop_recording()")
        try:
            if self.camera and self.is_recording:
                self.camera.stop_recording()
                
            self.is_recording = False
            self.recording = False
            self.video_encoder = None
            self.video_output = None
            self.status = "Recording stopped"
            
            # Restart preview
            if self.started:
                self.camera.stop()
                preview_config = self.create_preview_configuration()
                self.configure(preview_config)
                self.camera.start()
            
            logger.info("Recording stopped successfully")
        except Exception as e:
            self.status = f"Stop recording failed: {str(e)}"
            logger.error(f"Failed to stop recording: {e}")
    
    def capture_array(self, name="main"):
        """Capture a frame as a numpy array."""
        if not self.camera:
            raise Exception("Camera not initialized")
        
        try:
            # Skip frames if needed for performance
            for _ in range(self.skip_frames):
                pass  # Could implement frame skipping here if needed
            
            array = self.camera.capture_array(name)
            return array
        except Exception as e:
            logger.error(f"Failed to capture array: {e}")
            raise
    
    def capture_file(self, filename, name=None):
        """Capture a still image to a file."""
        with self._still_lock:
            return self._capture_still_file(filename, attempts=self.CAPTURE_MAX_ATTEMPTS)

    def capture_file_once(self, filename, *, still_profile=None, focus_dioptres=None):
        """Take one still for a durable remote command without internal retries."""
        if not self._still_lock.acquire(blocking=False):
            raise PiStillBusy("A local still is already in progress")
        try:
            if self.is_recording:
                raise PiStillBusy("A local video recording is active")
            return self._capture_still_file(filename, attempts=1, still_profile=still_profile, focus_dioptres=focus_dioptres)
        finally:
            self._still_lock.release()

    def _capture_still_file(self, filename, *, attempts, still_profile=None, focus_dioptres=None):
        logger.info(f"Pi camera: capture_file({filename})")
        if not self.camera:
            raise Exception("Camera not initialized")

        if focus_dioptres is not None:
            focus_dioptres = select_focus_dioptres(focus_dioptres)
        requested_focus = self._fixed_focus_dioptres if focus_dioptres is None else focus_dioptres
        was_started = self.started
        save_raw = self.save_raw
        last_exception = None

        for attempt in range(attempts):
            try:
                if self.started:
                    self.camera.stop()
                    self.started = False

                # Let Picamera2 negotiate the raw format and sensor size.
                still_config = self.create_still_configuration(raw={} if save_raw else None)
                controls = self.configure(still_config, strict_controls=True, still_profile=still_profile, focus_dioptres=focus_dioptres)
                if self.selected_still_mode is not None:
                    self._require_still_mode(self.camera.camera_configuration(), "negotiated")
                shutter_us = positive_integer(controls.get("ExposureTime")) if controls else None
                long_exposure = shutter_us is not None and shutter_us >= self.STILL_AWB_SETTLE_SECONDS * 1_000_000
                earliest_start_utc_ns = time.time_ns()
                # Long stills can take the first exposure of the new stream. Preview
                # frames and anything that started before the trigger stay ineligible.
                flush = time.monotonic_ns() if long_exposure else True
                self.camera.start()
                self.started = True

                if not long_exposure:
                    time.sleep(self.STILL_AWB_SETTLE_SECONDS)

                requested = {
                    "exposure_mode": self.exposure_mode,
                    "exposure_us": positive_integer(self.exposure_us) if self.exposure_mode == "manual" else None,
                    "analogue_gain": positive_gain(self.gain) if self.exposure_mode == "manual" else None,
                } if still_profile is None else still_profile.requested_controls()
                staging = (
                    TemporaryDirectory(prefix=STILL_PRIVATE_PREFIX, dir=Path(filename).parent)
                    if save_raw else nullcontext()
                )
                with staging as directory:
                    raw_dng = Path(directory) / "frame.dng" if save_raw else None
                    frame, metadata, received_at, configuration = read_completed_frame(self.camera, raw_dng, flush=flush)
                    if self.selected_still_mode is not None:
                        self._require_still_mode(configuration, "completed")
                    imaging = still_imaging(self.sensor_model, configuration, metadata)

                    self.camera.stop()
                    self.started = False

                    if was_started:
                        preview_config = self.create_preview_configuration()
                        self.configure(preview_config)
                        self.camera.start()
                        self.started = True
                        self.update_camera_settings()

                    # Still RGB888 provides the BGR byte order expected by OpenCV.
                    save_still_evidence(
                        filename, frame, metadata, received_at, requested, raw_dng=raw_dng,
                        earliest_start_utc_ns=earliest_start_utc_ns, imaging=imaging,
                        requested_focus_dioptres=requested_focus,
                    )

                self.capture_status = "Ready"
                logger.info(f"Successfully captured to {filename}")
                return True

            except Exception as exc:  # noqa: BLE001 - we need to retry on any failure
                last_exception = exc
                logger.exception(
                    "Failed to capture file on attempt %s/%s: %s",
                    attempt + 1,
                    attempts,
                    exc,
                )

                self.capture_status = f"Capture failed: {exc}"

                try:
                    if self.camera:
                        self.camera.stop()
                except Exception as stop_error:  # noqa: BLE001 - log and continue
                    logger.debug("Error stopping camera during capture retry: %s", stop_error)
                finally:
                    self.started = False

                if attempt < attempts - 1 and not isinstance(exc, PiStillModeMismatch):
                    backoff = self.CAPTURE_RETRY_BACKOFF * (2 ** attempt)
                    time.sleep(backoff)
                    continue

                # Final attempt failed; try to restore preview state if needed
                if was_started:
                    try:
                        preview_config = self.create_preview_configuration()
                        self.configure(preview_config)
                        self.camera.start()
                        self.started = True
                        self.update_camera_settings()
                    except Exception as restore_error:  # noqa: BLE001
                        logger.exception(
                            "Failed to restore preview after capture error: %s",
                            restore_error,
                        )
                break

        if last_exception is not None:
            logger.error(f"Failed to capture file: {last_exception}")

        raise last_exception if last_exception else Exception("Unknown capture failure")
    
    def capture_image(self):
        """Capture an image and return success status and image data.
        
        Returns:
            Tuple[bool, Optional[Any]]: Success status and image data if successful
        """
        logger.info("Pi camera: capture_image()")
        if not self.camera:
            raise Exception("Camera not initialized")
        
        try:
            # Capture to a temporary file first
            import tempfile
            import os
            
            with tempfile.NamedTemporaryFile(suffix='.jpg', delete=False) as tmp_file:
                temp_filename = tmp_file.name
            
            # Capture the image
            success = self.camera.capture_file(temp_filename)
            
            if success and os.path.exists(temp_filename):
                # Read the image data
                with open(temp_filename, 'rb') as f:
                    image_data = f.read()
                
                # Clean up temporary file
                os.unlink(temp_filename)
                
                logger.info("Image captured successfully")
                return True, image_data
            else:
                logger.error("Failed to capture image")
                return False, None
                
        except Exception as e:
            logger.error(f"Error capturing image: {e}")
            return False, None
    
    def cleanup(self):
        """Clean up camera resources."""
        logger.info("Pi camera: cleanup()")
        self.stop()
        if self.camera:
            self.camera.close()
            self.camera = None
        self.status = "Pi camera cleaned up"
    
    # Utility methods needed by web app
    def slider_to_us(self, slider_value):
        """Convert slider value to microseconds."""
        min_us = 100
        max_us = 200_000_000
        log_range = math.log(max_us / min_us)
        return int(min_us * math.exp(slider_value * log_range / 1000))
    
    def us_to_shutter_string(self, us):
        """Convert microseconds to a human-readable shutter speed string."""
        if us >= 1000000:  # 1 second or longer
            return f"{us/1000000:.1f}s"
        else:
            return f"1/{int(1000000/us)}"
    
    def gain_to_iso(self, gain):
        """Convert gain value to ISO equivalent."""
        return int(gain * 100)
    
    def iso_to_gain(self, iso):
        """Convert ISO value to gain."""
        return iso / 100.0
    
    def plan_still_controls(self, still_profile):
        """Report the controls the current still configuration would let WANDA send."""
        with self._still_lock:
            controls = self._resolve_exposure_controls(still_profile)
            return {
                "configured_frame_ceiling_us": self._frame_ceiling_us,
                "applicable": still_profile.accepts_controls(controls),
                "planned_controls": controls,
            }

    def _resolve_exposure_controls(self, still_profile):
        capabilities = self.camera.camera_controls
        controls = {}
        manual = still_profile is not None or self.exposure_mode == "manual"
        if "AeEnable" in capabilities:
            controls["AeEnable"] = not manual
        if manual:
            exposure = self.exposure_us if still_profile is None else still_profile.exposure_us
            gain = self.gain if still_profile is None else still_profile.analogue_gain
            exposure_limits = control_range(capabilities.get("ExposureTime"))
            if exposure_limits is not None:
                lower, upper = exposure_limits
                if self._frame_ceiling_us is not None:
                    upper = min(upper, self._frame_ceiling_us)
                if lower <= upper:
                    controls["ExposureTime"] = int(max(lower, min(exposure, upper)))
            gain_limits = control_range(capabilities.get("AnalogueGain"))
            if gain_limits is not None:
                lower, upper = gain_limits
                controls["AnalogueGain"] = max(lower, min(gain, upper))
        return controls

    def _apply_exposure_controls(self, still_profile=None):
        controls = self._resolve_exposure_controls(still_profile)
        if still_profile is not None and not still_profile.accepts_controls(controls):
            raise PiStillProfileMismatch("profile_unavailable", "The selected still mode cannot apply the capture profile")
        if controls:
            try:
                self.camera.set_controls(controls)
            except (RuntimeError, ValueError) as error:
                if still_profile is None:
                    raise
                raise PiStillProfileMismatch("profile_unavailable", "The camera refused the selected capture controls") from error
        return controls
    
    def get_exposure_seconds(self):
        """Get the current exposure time in seconds."""
        return self.exposure_us / 1000000.0
    
    def get_exposure_us(self):
        """Get the current exposure time in microseconds."""
        return self.exposure_us
    
    def set_exposure_us(self, us, gain=None):
        """Set exposure time in µs and analogue gain for low-light."""
        if not self.camera:
            raise Exception("Camera not initialized")

        with self._still_lock:
            self.exposure_us = us
            if gain is not None:
                self.gain = gain

            try:
                selected = self._apply_exposure_controls()
                logger.debug("Applied exposure controls: %s", selected)
            except Exception as e:
                logger.warning(f"Could not set exposure/gain: {e}")

    def update_camera_settings(self, *, strict=False):
        """Update camera settings based on current values with sensor limits."""
        if not self.camera:
            raise Exception("Camera not initialized")

        try:
            # Validate and clamp night vision intensity
            night_vision_intensity = max(1.0, min(self.night_vision_intensity, 80.0))  # Clamp between 1.0 and 80.0
            self.night_vision_intensity = night_vision_intensity  # Update the stored value

            # Handle night vision mode
            if self.night_vision_mode:
                self.use_digital_gain = True
                self.digital_gain = night_vision_intensity
            else:
                self.use_digital_gain = False
                self.digital_gain = 1.0

            with self._still_lock:
                controls = self._apply_exposure_controls()
            logger.debug("Applied camera controls: %s", controls)
            return controls
        except Exception as e:
            if strict:
                raise
            logger.warning(f"Could not update camera settings: {e}")
    
    def get_frame(self):
        """Get a frame as JPEG data."""
        try:
            # Capture array and convert to JPEG
            frame = self.capture_array()
            if frame is not None:
                # Apply digital gain if enabled
                if self.use_digital_gain and self.digital_gain > 1.0:
                    frame = np.clip(frame * self.digital_gain, 0, 255).astype(np.uint8)
                
                # Frame is already in BGR format from preview config (RGB888 outputs BGR)
                # No color conversion needed - cv2.imencode expects BGR
                
                # Encode to JPEG
                _, jpeg = cv2.imencode('.jpg', frame)
                return jpeg.tobytes()
        except Exception as e:
            logger.error(f"Error getting frame: {e}")
        return None
    
    def capture_still(self):
        """Capture a still image."""
        try:
            self.capture_status = "Capturing..."
            
            with self._still_lock:
                filename = self.get_next_capture_filename()
                self.capture_file(filename)
            
            self.capture_status = f"Image saved as {filename}"
            return True
        except Exception as e:
            self.capture_status = f"Capture failed: {str(e)}"
            logger.error(f"Error capturing still: {e}")
            return False
    
    def start_video(self):
        """Start video recording."""
        try:
            filename = f"{self.capture_dir}/video_{int(time.time())}.mp4"
            encoder = H264Encoder(bitrate=10000000)
            self.start_recording(encoder, filename)
            return True
        except Exception as e:
            logger.error(f"Error starting video: {e}")
            return False
    
    def stop_video(self):
        """Stop video recording."""
        try:
            self.stop_recording()
            return True
        except Exception as e:
            logger.error(f"Error stopping video: {e}")
            return False

    def capture_with_verification(self, filename):
        """Capture and verify exposure settings are applied correctly."""
        try:
            # Capture with flush to ensure fresh data
            image, metadata, _, _ = read_completed_frame(self.camera)

            # Verify exposure settings
            actual_us = metadata['ExposureTime']
            if abs(actual_us - self.exposure_us) > 1000:  # 1ms tolerance
                logger.warning(f"Exposure mismatch: requested {self.exposure_us}µs, actual {actual_us}µs")

            # Image is already in BGR format from still config (RGB888 outputs BGR)
            # No color conversion needed - cv2.imwrite expects BGR

            # Save the image
            cv2.imwrite(filename, image)

            logger.info(f"Successfully captured with verification to {filename}")
            return True

        except Exception as e:
            logger.error(f"Failed to capture with verification: {e}")
            raise

    def apply_color_correction(self):
        """Apply AWB settings for proper color balance."""
        if not self.camera or not self.started:
            return
            
        try:
            # Apply AWB controls - do NOT set ColourGains manually
            # AWB will automatically determine optimal red/blue gains
            # based on lighting conditions (critical for low light)
            controls = {
                "AwbEnable": True,
                "AwbMode": libcamera.controls.AwbModeEnum.Auto,
                # ColourGains intentionally omitted - let AWB handle it
                "Saturation": 1.0,  # Normal saturation
                "Brightness": 0.0,  # No brightness adjustment
                "Contrast": 1.0,    # Normal contrast
            }
            
            self.camera.set_controls(controls)
            logger.info("Applied AWB controls for color correction")
            
        except Exception as e:
            logger.warning(f"Could not apply color correction: {e}")
