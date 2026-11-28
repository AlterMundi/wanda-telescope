"""
Main entry point for Wanda astrophotography system.
Initializes all components and starts the web server.
"""
import config

# Preserve the Raspberry Pi deployment's server until it can be tested on hardware.
if not config.LOCAL_MODE:
    import eventlet

    eventlet.monkey_patch(socket=True, select=True, time=True, os=False, thread=False, subprocess=False)

import logging
import os
import sys
import signal
from web.app import WandaApp
from web.observatory_node import attach_observatory, create_configured_observatory
from camera import CameraFactory

# Configure logging
def setup_logging():
    """Set up logging configuration."""
    # Create a more robust logging configuration
    formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
    
    # Console handler
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)
    
    # File handler with error handling
    try:
        file_handler = logging.FileHandler('wanda.log')
        file_handler.setFormatter(formatter)
        handlers = [console_handler, file_handler]
    except Exception as e:
        print(f"Warning: Could not create log file handler: {e}")
        handlers = [console_handler]
    
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        handlers=handlers,
        force=True  # Force reconfiguration to avoid conflicts
    )
    
    # Ensure all handlers are properly configured
    root_logger = logging.getLogger()
    for handler in root_logger.handlers:
        handler.setFormatter(formatter)
    
    return logging.getLogger(__name__)

def initialize_camera():
    """Initialize the camera system.
    
    Returns:
        The initialized camera instance or None if initialization fails.
    """
    camera = None
    try:
        # Create camera instance using factory
        camera = CameraFactory.create_camera()
        capture_dir = os.environ.get("WANDA_CAPTURE_DIR")
        if capture_dir:
            camera.capture_dir = os.path.abspath(os.path.expanduser(capture_dir))
            os.makedirs(camera.capture_dir, exist_ok=True)
        
        # Initialize the camera hardware
        camera.initialize()
        
        # Configure camera for preview
        preview_config = camera.create_preview_configuration()
        camera.configure(preview_config)
        
        # Start the camera
        camera.start()
        
        # Save the original camera state for restoration on exit
        camera.save_original_state()
        
        print("Camera initialized successfully")
        return camera
    except Exception as e:
        print("\n" + "="*60)
        print("CAMERA INITIALIZATION FAILED")
        print("="*60)
        print(f"\n{e}\n")
        print("="*60)
        if camera is not None:
            try:
                camera.cleanup()
            except Exception:
                logging.exception("Error cleaning up camera after failed startup")
        print("Please fix the hardware issue and restart the application.\n")
        return None

def signal_handler(sig, frame):
    """Handle termination signals."""
    print("Received termination signal, shutting down...")
    if 'camera' in globals() and camera is not None:
        try:
            # Restore original camera state before cleanup
            camera.restore_original_state()
            camera.stop()
            camera.cleanup()
            print("Camera restored to original state and cleaned up")
        except Exception as e:
            print(f"Error during camera cleanup: {e}")
    
    # Flush all logging handlers before exit
    try:
        logging.shutdown()
    except Exception as e:
        print(f"Error during logging shutdown: {e}")
    
    sys.exit(0)

def main():
    """Main application entry point."""
    print("Starting Wanda Astrophotography System")
    
    # Register signal handlers for graceful shutdown
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)
    
    # Initialize camera
    global camera
    camera = initialize_camera()

    # Create and run the web application
    if camera is None:
        print("Cannot start web application without camera.")
        print("Please fix the camera issue and restart the application.")
        sys.exit(1)

    origins = config.LOCAL_ORIGINS if config.LOCAL_MODE else ["*"]
    try:
        archive = None
        observatory_config = os.environ.get("WANDA_OBSERVATORY_CONFIG")
        if observatory_config is not None:
            if not config.LOCAL_MODE:
                raise ValueError("Protected observations require WANDA_LOCAL=1 for a loopback listener")
            archive = create_configured_observatory(observatory_config, camera)
        app = WandaApp(camera=camera, cors_origins=origins)
        if archive is not None:
            attach_observatory(app.app, archive)
        app.run()
    except Exception as e:
        print(f"Error running application: {e}")
        if camera is not None:
            try:
                # Restore original camera state before cleanup
                camera.restore_original_state()
                camera.stop()
                camera.cleanup()
            except:
                pass
        sys.exit(1)

if __name__ == "__main__":
    logger = setup_logging()
    main()
