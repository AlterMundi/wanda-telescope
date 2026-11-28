import { afterEach, beforeEach, expect, test, vi } from "vitest"
import { captureSessionHeader } from "@/lib/capture-protocol"
import { GET, POST } from "./route"

const origin = "https://wanda.example"
const route = origin + "/observation-capture"
const cookie = "__Host-home=" + "a".repeat(43)
const command = { node_id: "wanda-01", request_id: "attempt-A", observed_revision: "b".repeat(64) }
const upstream = vi.fn()

beforeEach(() => {
  vi.stubEnv("WANDA_ARCHIVE_PORT", "5055")
  vi.stubEnv("WANDA_CAPTURE_ORIGIN", origin)
  vi.stubGlobal("fetch", upstream)
  upstream.mockReset().mockImplementation(async () => new Response("{}", {
    headers: { "Content-Type": "application/json", "Set-Cookie": "unexpected=true" },
  }))
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.unstubAllEnvs()
})

async function session() {
  const response = await GET(new Request(route + "?availability=1", { headers: { Cookie: cookie } }))
  const value = response.headers.get(captureSessionHeader)
  if (!value) throw new Error("Expected the browser session bound to the current Home cookie")
  return value
}

function post(proof: string, options: { origin?: string; site?: string; cookie?: string; body?: string } = {}) {
  return POST(new Request(route, { method: "POST", headers: {
    Cookie: options.cookie ?? cookie, Origin: options.origin ?? origin, "Sec-Fetch-Site": options.site ?? "same-origin",
    "Content-Type": "application/json", [captureSessionHeader]: proof,
  }, body: options.body ?? JSON.stringify(command) }))
}

test("the capture proxy is opt-in and forwards only the authorized availability check", async () => {
  vi.stubEnv("WANDA_CAPTURE_ORIGIN", "http://wanda.example")
  expect((await GET(new Request(route + "?availability=1", { headers: { Cookie: cookie } }))).status).toBe(404)
  expect(upstream).not.toHaveBeenCalled()
  vi.stubEnv("WANDA_CAPTURE_ORIGIN", origin)
  upstream.mockResolvedValueOnce(new Response(null, { status: 403 }))
  const denied = await GET(new Request(route + "?availability=1", { headers: { Cookie: cookie } }))
  expect(denied.status).toBe(403)
  expect(denied.headers.has(captureSessionHeader)).toBe(false)
  expect(await session()).toMatch(/^[0-9a-f]{64}$/)
  const [url, options] = upstream.mock.calls[1]
  expect(url).toBe("http://127.0.0.1:5055/api/observatory/v1/capture/availability")
  expect(options.headers.get("Cookie")).toBe(cookie)
})

test("requires exact origin, session and bounded typed data before forwarding a write", async () => {
  const scope = await session()
  upstream.mockClear()
  expect((await post(scope, { origin: "https://elsewhere.example" })).status).toBe(403)
  expect((await post(scope, { site: "same-site" })).status).toBe(403)
  expect((await post(scope, { cookie: "__Host-home=" + "z".repeat(43) })).status).toBe(401)
  expect((await post(scope, { cookie: cookie + "; " + cookie })).status).toBe(401)
  expect((await post(scope, { body: " ".repeat(1025) })).status).toBe(400)
  expect((await post(scope, { body: JSON.stringify({ ...command, shutter: 100 }) })).status).toBe(400)
  expect(upstream).not.toHaveBeenCalled()
  const response = await post(scope)
  const [url, options] = upstream.mock.calls[0]
  expect(url).toBe("http://127.0.0.1:5055/api/observatory/v1/capture")
  expect(JSON.parse(options.body)).toEqual(command)
  expect(options.headers.get("Origin")).toBe(origin)
  expect(options.headers.has(captureSessionHeader)).toBe(false)
  expect(options.redirect).toBe("error")
  expect(response.headers.has("Set-Cookie")).toBe(false)
  expect(response.headers.get("Cache-Control")).toBe("private, no-store")
})

test("normalizes an exact status lookup and blocks duplicate or additional query fields", async () => {
  const proof = await session()
  const headers = { Cookie: cookie, [captureSessionHeader]: proof }
  const query = `request_id=${command.request_id}&observed_revision=${command.observed_revision}`
  expect((await GET(new Request(route + "?" + query + "&request_id=other", { headers }))).status).toBe(400)
  expect((await GET(new Request(route + "?" + query, { headers: { Cookie: cookie } }))).status).toBe(401)
  expect((await GET(new Request(route + "?" + query, { headers }))).status).toBe(200)
  expect(upstream.mock.lastCall?.[0]).toBe("http://127.0.0.1:5055/api/observatory/v1/capture?" + query)
  expect(upstream.mock.lastCall?.[1].method).toBe("GET")
})
