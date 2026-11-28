import { Blob } from "node:buffer"
import { createHash, webcrypto } from "node:crypto"
import { afterEach, beforeEach, expect, test, vi } from "vitest"

import { loadArchivedObservation } from "./archived-observation"

const revisionHeader = "Wanda-Observation-Revision"

function capture(id: string) {
  const jpeg = `Fixture image ${id}`
  const manifest = JSON.stringify({
    schema: "wanda.observation/v1", state: "completed", node_id: "wanda-test", capture_id: id,
    completed_at_utc: "2025-11-28T03:00:01Z", provenance: { kind: "simulated" },
    image: {
      width_px: 24, height_px: 16, path: `media/${id}.jpg`, mime_type: "image/jpeg",
      byte_count: jpeg.length, sha256: createHash("sha256").update(jpeg).digest("hex"),
    },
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
})
