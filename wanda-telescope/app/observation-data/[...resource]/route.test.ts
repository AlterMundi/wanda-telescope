import { afterEach, expect, test, vi } from "vitest"

import { GET } from "./route"

afterEach(() => {
  vi.unstubAllEnvs()
  vi.unstubAllGlobals()
})

function route(resource: string[], headers?: HeadersInit) {
  return GET(new Request("https://wanda.example/observation-data/" + resource.join("/"), { headers }), {
    params: Promise.resolve({ resource }),
  })
}

test("rejects unselected backends and paths before forwarding credentials", async () => {
  const upstream = vi.fn()
  vi.stubGlobal("fetch", upstream)
  vi.stubEnv("WANDA_ARCHIVE_PORT", "")
  expect((await route(["status"])).status).toBe(404)
  vi.stubEnv("WANDA_ARCHIVE_PORT", "5055")
  for (const resource of [["capture"], ["media", "../image.jpg"], ["latest.json", "extra"], ["preview"]]) {
    const result = await route(resource, { Cookie: "__Host-home=test-only" })
    expect(result.status).toBe(404)
  }
  expect(upstream).not.toHaveBeenCalled()
})

test("forwards only the Home session and selection headers to the local protected archive", async () => {
  vi.stubEnv("WANDA_ARCHIVE_PORT", "5055")
  const upstream = vi.fn().mockResolvedValue(new Response("denied", {
    status: 403,
    headers: { "Set-Cookie": "unexpected=true", "Cache-Control": "public" },
  }))
  vi.stubGlobal("fetch", upstream)
  const result = await route(["media", "capture.jpg"], {
    Cookie: "unrelated=value; __Host-home=test-only", Range: "bytes=0-11", Authorization: "unrelated",
  })
  const [url, options] = upstream.mock.calls[0]
  expect(url).toBe("http://127.0.0.1:5055/api/observatory/v1/media/capture.jpg")
  expect(Array.from(options.headers)).toEqual([["cookie", "__Host-home=test-only"], ["range", "bytes=0-11"]])
  expect(options.redirect).toBe("error")
  expect(result.status).toBe(403)
  expect(result.headers.get("Cache-Control")).toBe("private, no-store")
  expect(result.headers.has("Set-Cookie")).toBe(false)
})
