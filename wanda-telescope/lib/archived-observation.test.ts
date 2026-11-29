import { Blob } from "node:buffer"
import { createHash, webcrypto } from "node:crypto"
import { afterEach, beforeEach, expect, test, vi } from "vitest"

import { loadArchivedObservation } from "./archived-observation"

const revisionHeader = "Wanda-Observation-Revision"

function capture(id: string, extra: Record<string, unknown> = {}) {
  const jpeg = `Fixture image ${id}`
  const manifest = JSON.stringify({
    schema: "wanda.observation/v1", state: "completed", node_id: "wanda-test", capture_id: id,
    completed_at_utc: "2025-11-28T03:00:01Z", provenance: { kind: "simulated" },
    image: {
      width_px: 24, height_px: 16, path: `media/${id}.jpg`, mime_type: "image/jpeg",
      byte_count: jpeg.length, sha256: createHash("sha256").update(jpeg).digest("hex"),
    },
    ...extra,
  })
  const revision = createHash("sha256").update(manifest).digest("hex")
  const status = JSON.stringify({ data: {
    schema: "wanda.node-status/v1", availability: "archived", camera_ready: false, mode: "fixture",
    observation_revision: revision, node_id: "wanda-test", latest_capture_id: id,
  } })
  return { id, jpeg, manifest, revision, status }
}

const original = capture("original")
const replacement = capture("replacement")
const resource = (path: string) => `/observation-data/${path}`
const response = (body: string, revision: string) => new Response(body, { headers: { [revisionHeader]: revision } })

beforeEach(() => {
  vi.stubGlobal("window", { isSecureContext: true })
  vi.stubGlobal("crypto", webcrypto)
  vi.stubGlobal("Blob", Blob)
})
afterEach(() => vi.unstubAllGlobals())

test.each(["manifest", "media"])("recovers once if selection changes at the %s read", async changedAt => {
  const fetcher = vi.fn().mockResolvedValueOnce(response(original.status, original.revision))
  if (changedAt === "media") fetcher.mockResolvedValueOnce(response(original.manifest, original.revision))
  fetcher.mockResolvedValueOnce(new Response(null, { status: 409 }))
    .mockResolvedValueOnce(response(replacement.status, replacement.revision))
    .mockResolvedValueOnce(response(replacement.manifest, replacement.revision))
    .mockResolvedValueOnce(response(replacement.jpeg, replacement.revision))
  vi.stubGlobal("fetch", fetcher)

  const archive = await loadArchivedObservation(new AbortController().signal)
  expect(archive.revision).toBe(replacement.revision)
  expect(archive.capture).toBe(replacement.id)
  expect(await archive.jpeg.text()).toBe(replacement.jpeg)
  expect(fetcher.mock.calls.map(([path, options]) => [path, options.headers?.[revisionHeader]])).toEqual([
    [resource("status"), undefined],
    [resource("latest.json"), original.revision],
    ...(changedAt === "media" ? [[resource("media/original.jpg"), original.revision]] : []),
    [resource("status"), undefined],
    [resource("latest.json"), replacement.revision],
    [resource("media/replacement.jpg"), replacement.revision],
  ])
})

test("repeated selection changes stop rather than mixing snapshots", async () => {
  const stale = () => new Response(null, { status: 409 })
  const fetcher = vi.fn().mockResolvedValueOnce(response(original.status, original.revision))
    .mockResolvedValueOnce(stale()).mockResolvedValueOnce(response(replacement.status, replacement.revision))
    .mockResolvedValueOnce(stale())
  vi.stubGlobal("fetch", fetcher)
  await expect(loadArchivedObservation(new AbortController().signal)).rejects.toThrow("selected observation changed")
  expect(fetcher).toHaveBeenCalledTimes(4)
})

test.each([
  [response("Unexpected bytes", original.revision), "did not match its verified manifest"],
  [response(original.jpeg, replacement.revision), "invalid archive revision"],
  [new Response(null, { status: 403 }), "does not have permission"],
])("no retry follows altered media or denied authority", async (media, error) => {
  const fetcher = vi.fn().mockResolvedValueOnce(response(original.status, original.revision))
    .mockResolvedValueOnce(response(original.manifest, original.revision)).mockResolvedValueOnce(media)
  vi.stubGlobal("fetch", fetcher)
  await expect(loadArchivedObservation(new AbortController().signal)).rejects.toThrow(error)
  expect(fetcher).toHaveBeenCalledTimes(3)
})

test("continues to verify an older archive that does not send the selection header", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(new Response(original.status))
    .mockResolvedValueOnce(new Response(original.manifest)).mockResolvedValueOnce(new Response(original.jpeg)))
  const archive = await loadArchivedObservation(new AbortController().signal)
  expect(archive.revision).toBe(original.revision)
  expect(archive.horizon).toBeNull()
})

const survey = { kind: "simulated", coverage_report_sha256: "d".repeat(64) }
const horizon = {
  schema: "wanda.horizon-samples/v1", zenith_xy_px: [11, 7],
  samples: [
    { image_bearing_deg: 0, state: "visible", xy_px: [22, 7] },
    { image_bearing_deg: 90, state: "outside_bracket", xy_px: null },
    { image_bearing_deg: 180, state: "visible", xy_px: [1, 7] },
    { image_bearing_deg: 270, state: "unrecorded", xy_px: null },
  ],
}
const pixelCoordinates = { pixel_origin: "top-left", pixel_x: "right", pixel_y: "down" }

function provideArchive(extra: Record<string, unknown>) {
  const frame = capture("surveyed", extra)
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response(frame.status, frame.revision))
    .mockResolvedValueOnce(response(frame.manifest, frame.revision)).mockResolvedValueOnce(response(frame.jpeg, frame.revision)))
}

test("keeps the exact surveyed image points and flags incomplete horizon bearings", async () => {
  provideArchive({ provenance: survey, orientation: { ...pixelCoordinates, horizon_samples: horizon } })
  const archive = await loadArchivedObservation(new AbortController().signal)
  expect(archive.horizon).toEqual({
    zenith: [11, 7],
    projection: null,
    samples: [
      { bearing: 0, state: "visible", point: [22, 7] },
      { bearing: 90, state: "outside_bracket", point: null },
      { bearing: 180, state: "visible", point: [1, 7] },
      { bearing: 270, state: "unrecorded", point: null },
    ],
  })
})

const fixedPose = { ...survey, fixed_pose_id: "roof-a", optics_setup_id: "optics-2" }
const projection = {
  schema: "wanda.fixed-zenith-projection/v1", projection: "ARC", azimuth_sign: -1,
  north_image_bearing_deg: 32, radial_scale_px: 7, max_check_error_px: 0.25,
}

test("reads the surveyed north direction inside its pinned observation", async () => {
  provideArchive({ provenance: fixedPose,
    orientation: { ...pixelCoordinates, horizon_samples: horizon, zenith_projection: projection } })
  const archive = await loadArchivedObservation(new AbortController().signal)
  expect(archive.horizon?.projection).toEqual({ north: 32, projection: "ARC", error: 0.25 })
})

test.each([
  { provenance: survey },
  { orientation: { ...pixelCoordinates, zenith_projection: projection } },
  { orientation: { ...pixelCoordinates, horizon_samples: horizon,
    zenith_projection: { ...projection, north_image_bearing_deg: 360 } } },
])("rejects a zenith projection missing its verified geometry or pose", async changes => {
  provideArchive({ provenance: fixedPose,
    orientation: { ...pixelCoordinates, horizon_samples: horizon, zenith_projection: projection }, ...changes })
  await expect(loadArchivedObservation(new AbortController().signal)).rejects.toThrow(/zenith projection/)
})

test.each([["unverified", { provenance: { kind: "simulated" } }, "invalid surveyed horizon"],
  ["out-of-frame", { orientation: { ...pixelCoordinates, horizon_samples: { ...horizon, zenith_xy_px: [24, 7] } } },
    "outside the archived image"]])("refuses %s horizon geometry", async (_case, changes, message) => {
  provideArchive({ provenance: survey, orientation: { ...pixelCoordinates, horizon_samples: horizon }, ...changes })
  await expect(loadArchivedObservation(new AbortController().signal)).rejects.toThrow(message)
})
