const endpoint = "/observation-data"
const sha256 = /^[a-f0-9]{64}$/
const observationId = /^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$/
const revisionHeader = "Wanda-Observation-Revision"

class ArchiveSelectionChanged extends Error {
  constructor() {
    super("The selected observation changed. Refresh to load the current archive.")
  }
}

function dataObject(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new Error("WANDA returned an invalid observation.")
  }
  return value as Record<string, unknown>
}

function measured(value: unknown) {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? value : null
}

function imagePoint(point: unknown, width: number, height: number): [number, number] {
  if (Array.isArray(point) && point.length === 2 &&
      typeof point[0] === "number" && point[0] >= 0 && point[0] <= width - 1 &&
      typeof point[1] === "number" && point[1] >= 0 && point[1] <= height - 1) return [point[0], point[1]]
  throw new Error("WANDA returned a surveyed point outside the archived image.")
}

function zenithProjection(raw: unknown, provenance: Record<string, unknown>) {
  const value = dataObject(raw)
  const { schema, projection, azimuth_sign: sign, north_image_bearing_deg: north,
    radial_scale_px: scale, max_check_error_px: error } = value
  if (Object.keys(value).length !== 6 || schema !== "wanda.fixed-zenith-projection/v1" ||
      (projection !== "ARC" && projection !== "ZEA") || (sign !== 1 && sign !== -1) ||
      typeof north !== "number" || !(north >= 0 && north < 360) || measured(scale) === null ||
      typeof error !== "number" || !Number.isFinite(error) || error < 0 ||
      ![provenance.fixed_pose_id, provenance.optics_setup_id].every(id => typeof id === "string" && observationId.test(id))) {
    throw new Error("WANDA returned an invalid surveyed zenith projection.")
  }
  return { north, projection, error }
}

function horizonSamples(orientation: unknown, provenance: Record<string, unknown>, width: number, height: number) {
  if (orientation == null) return null
  const image = dataObject(orientation)
  const hasProjection = Object.hasOwn(image, "zenith_projection")
  if (!Object.hasOwn(image, "horizon_samples")) {
    if (hasProjection) throw new Error("WANDA returned a zenith projection without horizon geometry.")
    return null
  }
  const survey = provenance.coverage_report_sha256
  const geometry = dataObject(image.horizon_samples)
  if (geometry.schema !== "wanda.horizon-samples/v1" || !Array.isArray(geometry.samples) ||
      geometry.samples.length > 8 || typeof survey !== "string" || !sha256.test(survey) ||
      image.pixel_origin !== "top-left" || image.pixel_x !== "right" || image.pixel_y !== "down") {
    throw new Error("WANDA returned invalid surveyed horizon geometry.")
  }
  const zenith = imagePoint(geometry.zenith_xy_px, width, height)
  let previous = -1
  const samples = geometry.samples.map(value => {
    const sample = dataObject(value)
    const { image_bearing_deg: bearing, state } = sample
    if (typeof bearing !== "number" || !Number.isInteger(bearing) || bearing % 45 !== 0 ||
        bearing <= previous || bearing > 315 ||
        (state !== "visible" && state !== "outside_bracket" && state !== "unrecorded") ||
        (state !== "visible" && sample.xy_px !== null)) {
      throw new Error("WANDA returned an invalid surveyed horizon sample.")
    }
    previous = bearing
    return { bearing, state, point: state === "visible" ? imagePoint(sample.xy_px, width, height) : null }
  })
  if (![0, 90, 180, 270].every(bearing => samples.some(sample => sample.bearing === bearing))) {
    throw new Error("WANDA returned incomplete surveyed axes.")
  }
  return { zenith, samples, projection: hasProjection ? zenithProjection(image.zenith_projection, provenance) : null }
}

async function readArchive(path: string, signal: AbortSignal, revision?: string) {
  const headers = revision ? { [revisionHeader]: revision } : undefined
  const response = await fetch(`${endpoint}/${path}`, { cache: "no-store", signal, headers })
  if (response.status === 401) throw new Error("Sign in through the authorized Home link to view this observation.")
  if (response.status === 403) throw new Error("Your account does not have permission to view this observation.")
  if (response.status === 404) throw new Error("No archived observation is available on this WANDA instance.")
  if (revision && response.status === 409) throw new ArchiveSelectionChanged()
  if (!response.ok) throw new Error("The archive is temporarily unavailable.")
  return response
}

async function digest(bytes: ArrayBuffer) {
  const hash = await crypto.subtle.digest("SHA-256", bytes)
  return Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, "0")).join("")
}

export async function loadArchivedObservation(signal: AbortSignal) {
  if (!window.isSecureContext || !crypto.subtle) {
    throw new Error("Open WANDA through its secure address to verify an observation.")
  }
  try {
    return await loadSelection(signal)
  } catch (error) {
    if (!(error instanceof ArchiveSelectionChanged) || signal.aborted) throw error
    return loadSelection(signal)
  }
}

async function loadSelection(signal: AbortSignal) {
  const statusResponse = await readArchive("status", signal)
  const status = dataObject(dataObject(await statusResponse.json()).data)
  if (
    status.schema !== "wanda.node-status/v1" || status.availability !== "archived" ||
    status.camera_ready !== false || typeof status.observation_revision !== "string" ||
    !sha256.test(status.observation_revision)
  ) throw new Error("WANDA returned an invalid archive status.")
  const revision = status.observation_revision
  const revisionAware = statusResponse.headers.has(revisionHeader)
  if (revisionAware && statusResponse.headers.get(revisionHeader) !== revision) {
    throw new Error("WANDA returned an invalid archive revision.")
  }
  const manifestResponse = await readArchive("latest.json", signal, revision)
  if (revisionAware && manifestResponse.headers.get(revisionHeader) !== revision) {
    throw new Error("WANDA returned an invalid archive revision.")
  }
  const manifest = await manifestResponse.arrayBuffer()
  if (await digest(manifest) !== revision) {
    if (!revisionAware) throw new Error("The selected observation changed. Refresh to load the current archive.")
    throw new Error("The archive manifest did not match its verified revision.")
  }

  const observation = dataObject(JSON.parse(new TextDecoder().decode(manifest)))
  const image = dataObject(observation.image)
  const provenance = dataObject(observation.provenance)
  const { capture_id: capture, node_id: node, completed_at_utc: capturedAt } = observation
  const { width_px: width, height_px: height, byte_count: bytes, sha256: imageDigest } = image
  if (
    observation.schema !== "wanda.observation/v1" || observation.state !== "completed" ||
    typeof capture !== "string" || !observationId.test(capture) || capture !== status.latest_capture_id ||
    typeof node !== "string" || !observationId.test(node) || node !== status.node_id ||
    typeof capturedAt !== "string" || !Number.isFinite(Date.parse(capturedAt)) ||
    !capturedAt.endsWith("Z") ||
    (provenance.kind !== "physical" && provenance.kind !== "simulated") ||
    status.mode !== (provenance.kind === "simulated" ? "fixture" : "recorded") ||
    image.mime_type !== "image/jpeg" || image.path !== `media/${capture}.jpg` ||
    typeof imageDigest !== "string" || !sha256.test(imageDigest) ||
    typeof width !== "number" || !Number.isSafeInteger(width) || width <= 0 ||
    typeof height !== "number" || !Number.isSafeInteger(height) || height <= 0
  ) throw new Error("WANDA returned an invalid archive manifest.")

  const jpegResponse = await readArchive(image.path, signal, revision)
  if (revisionAware && jpegResponse.headers.get(revisionHeader) !== revision) {
    throw new Error("WANDA returned an invalid archive revision.")
  }
  const jpeg = await jpegResponse.arrayBuffer()
  if (jpeg.byteLength !== bytes || await digest(jpeg) !== imageDigest) {
    throw new Error("The archived JPEG did not match its verified manifest.")
  }
  const field = observation.field_of_view == null ? null : dataObject(observation.field_of_view)
  const horizontal = measured(field?.horizontal_deg)
  const vertical = measured(field?.vertical_deg)
  const horizon = horizonSamples(observation.orientation, provenance, width, height)
  return {
    capture, node, capturedAt, width, height, revision, imageDigest,
    jpeg: new Blob([jpeg], { type: "image/jpeg" }),
    simulated: provenance.kind === "simulated",
    lens: typeof provenance.lens === "string" ? provenance.lens : null,
    exposure: measured(observation.exposure_us),
    gain: measured(observation.analogue_gain),
    fieldOfView: horizontal !== null && vertical !== null ? `${horizontal}° × ${vertical}°` : null,
    horizon,
  }
}
