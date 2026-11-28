const preview = document.querySelector("#preview")
const startButton = document.querySelector("#start")
const stopButton = document.querySelector("#stop")
const captureButton = document.querySelector("#capture")
const cameraPicker = document.querySelector("#picker")
const cameraSelect = document.querySelector("#camera")
const previewEmpty = document.querySelector("#empty")
const galleryEmpty = document.querySelector("#gallery-empty")
const gallery = document.querySelector("#captures")
const status = document.querySelector("#status")
const media = navigator.mediaDevices
const captures = []
const captureLimit = 12
let stream = null
let operation = 0
let captureNumber = 0

function stopTracks() {
  for (const track of stream?.getTracks() ?? []) track.stop()
  stream = null
  preview.srcObject = null
  preview.hidden = true
  previewEmpty.hidden = false
  captureButton.disabled = true
  stopButton.hidden = true
  startButton.hidden = false
}

function stopCamera(message = "Camera stopped.") {
  operation += 1
  stopTracks()
  startButton.disabled = false
  cameraSelect.disabled = false
  status.textContent = message
}

function describeError(error) {
  switch (error.name) {
    case "NotAllowedError": return "Allow camera access for this site and in macOS camera settings, then try again."
    case "NotFoundError": return "No camera found. Connect your camera, then try again."
    case "OverconstrainedError": return "That camera is unavailable. Reconnect it or choose another."
    case "NotReadableError": return "Could not read the camera. Close other apps that are using it and try again."
    default: return "Could not start the camera. Check the connection and try again."
  }
}

async function updateCameraList(activeId) {
  const currentOperation = operation
  const cameras = (await media.enumerateDevices()).filter(device => device.kind === "videoinput")
  if (currentOperation !== operation) return
  cameraSelect.replaceChildren(...cameras.map((device, index) => (
    new Option(device.label || `Camera ${index + 1}`, device.deviceId)
  )))
  if (cameras.some(device => device.deviceId === activeId)) {
    cameraSelect.value = activeId
  } else if (stream && cameras.length > 1) {
    cameraSelect.prepend(new Option("Choose a camera", "", true, true))
  }
  cameraPicker.hidden = cameras.length < 2
}

async function startCamera(deviceId) {
  const currentOperation = ++operation
  stopTracks()
  startButton.disabled = true
  cameraSelect.disabled = true
  status.textContent = "Waiting for camera access…"
  try {
    const connected = await media.getUserMedia({
      audio: false,
      video: {
        ...(deviceId ? { deviceId: { exact: deviceId } } : {}),
        width: { ideal: 1920 },
        height: { ideal: 1080 },
      },
    })
    if (currentOperation !== operation) {
      connected.getTracks().forEach(track => track.stop())
      return
    }
    stream = connected
    const [track] = connected.getVideoTracks()
    track.addEventListener("ended", () => {
      if (stream === connected) stopCamera("Camera disconnected. Reconnect it and start the preview again.")
    }, { once: true })
    preview.srcObject = connected
    preview.hidden = false
    previewEmpty.hidden = true
    await preview.play()
    if (currentOperation !== operation) return
    startButton.hidden = true
    stopButton.hidden = false
    captureButton.disabled = false
    status.textContent = `${track.label || "Camera"} · ${preview.videoWidth} × ${preview.videoHeight}`
    try {
      await updateCameraList(track.getSettings().deviceId)
    } catch {
      // Preview and capture are still available if the browser cannot enumerate other inputs.
    }
  } catch (error) {
    if (currentOperation === operation) stopCamera(describeError(error))
  } finally {
    if (currentOperation === operation) {
      startButton.disabled = false
      cameraSelect.disabled = false
    }
  }
}

function showCapture(blob, filename) {
  const url = URL.createObjectURL(blob)
  const item = document.createElement("li")
  const image = document.createElement("img")
  const link = document.createElement("a")
  image.src = url
  image.alt = filename
  link.href = url
  link.download = filename
  link.textContent = "Download JPEG"
  link.setAttribute("aria-label", `Download ${filename}`)
  item.append(image, link)
  gallery.prepend(item)
  galleryEmpty.hidden = true
  captures.unshift({ item, url })
  if (captures.length > captureLimit) {
    const removed = captures.pop()
    URL.revokeObjectURL(removed.url)
    removed.item.remove()
  }
}

function captureImage() {
  if (!stream || !preview.videoWidth || !preview.videoHeight) return
  const canvas = document.createElement("canvas")
  canvas.width = preview.videoWidth
  canvas.height = preview.videoHeight
  const context = canvas.getContext("2d")
  if (!context) {
    status.textContent = "Could not prepare the image."
    return
  }
  context.drawImage(preview, 0, 0)
  const timestamp = new Date().toISOString().replace(/[:.]/g, "-")
  const filename = `wanda-${timestamp}-${++captureNumber}.jpg`
  captureButton.disabled = true
  const currentOperation = operation
  canvas.toBlob(blob => {
    if (currentOperation === operation) captureButton.disabled = false
    if (!blob) {
      status.textContent = "Could not save the image. Try another capture."
      return
    }
    showCapture(blob, filename)
    if (currentOperation === operation) status.textContent = `Captured ${canvas.width} × ${canvas.height} JPEG. Ready to download.`
  }, "image/jpeg", 0.95)
}

if (media?.getUserMedia) {
  startButton.addEventListener("click", () => startCamera(cameraSelect.value))
  stopButton.addEventListener("click", () => {
    stopCamera()
    startButton.focus()
  })
  cameraSelect.addEventListener("change", () => {
    if (cameraSelect.value) startCamera(cameraSelect.value)
  })
  media.addEventListener("devicechange", () => {
    if (stream) updateCameraList(stream.getVideoTracks()[0].getSettings().deviceId).catch(() => {})
  })
  captureButton.addEventListener("click", captureImage)
  window.addEventListener("pagehide", () => stopCamera())
} else {
  startButton.disabled = true
  status.textContent = "Camera access needs a supported browser and a secure page."
}
