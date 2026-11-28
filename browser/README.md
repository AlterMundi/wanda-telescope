# WANDA browser camera

This browser mode uses video inputs exposed by the computer running the browser. It opens a preview after **Start camera** and site permission, lets the visitor choose an available camera, and makes JPEGs at the active video resolution. **Download JPEG** saves the image on that computer. Preview frames, JPEGs and camera selections stay in the tab. The browser stops the active track on **Stop camera**, when changing devices, and when leaving the page.

Open this mode as a top-level page on HTTPS. Serve the three static files from the same authenticated origin with permission for that origin to use the camera. The sandboxed Home artifact viewer is unsuitable for this permission model. The provided `home-route.cjs` handler protects the exact route and its assets through the hosting service's existing Home identity verifier. It declares camera-only permission and disables script network connections. It needs no API, server-side camera, upload endpoint or persistent storage.

The Raspberry Pi node and its Python hardware API remain the primary WANDA application. Mount control, timed observations and camera-specific sensor controls belong to the Pi. Browser mode accesses ordinary video inputs such as a USB UVC webcam or HDMI capture adapter. An astronomy camera that only exposes a vendor SDK needs a separate adapter.

For a physical test on macOS, open the authenticated HTTPS route in a regular browser, choose **Start camera**, and allow camera access. Select the external camera by name. Move a hand in front of its lens, capture a frame, download and open the JPEG, then choose **Stop camera** and check that the camera indicator clears.
