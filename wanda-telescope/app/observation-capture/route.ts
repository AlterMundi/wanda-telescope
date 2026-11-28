import { createHash } from "node:crypto"
import { captureRequestId, captureSessionHeader, observationRevision, readCaptureCommand } from "@/lib/capture-protocol"
import { homeSessionCookies, localObservationApi, privateObservationHeaders as privateHeaders } from "@/lib/observation-upstream"

const cookieFormat = /^__Host-home=[A-Za-z0-9_-]{43}$/

function empty(status: number) {
  return new Response(null, { status, headers: privateHeaders })
}

function binding(request: Request) {
  const api = localObservationApi()
  const origin = process.env.WANDA_CAPTURE_ORIGIN
  if (!api || !origin || !origin.startsWith("https://") || URL.parse(origin)?.origin !== origin) return empty(404)
  const [cookie, duplicate] = homeSessionCookies(request)
  if (!cookie || duplicate || !cookieFormat.test(cookie)) return empty(401)
  const session = createHash("sha256").update("wanda-capture-browser\0").update(cookie).digest("hex")
  return { url: api + "/capture", origin, cookie, session }
}

type Binding = Exclude<ReturnType<typeof binding>, Response>

async function forward(selected: Binding, path: string, command?: string, availability = false) {
  const headers = new Headers({ Cookie: selected.cookie, Accept: "application/json" })
  if (command) {
    headers.set("Origin", selected.origin)
    headers.set("Content-Type", "application/json")
  }
  try {
    const response = await fetch(selected.url + path, {
      method: command ? "POST" : "GET", body: command, headers, cache: "no-store", redirect: "error",
      signal: AbortSignal.timeout(command ? 20_000 : 5_000),
    })
    const output = new Headers(privateHeaders)
    if (response.headers.get("Content-Type")?.split(";")[0] === "application/json") {
      output.set("Content-Type", "application/json")
    }
    if (availability && response.ok) output.set(captureSessionHeader, selected.session)
    return new Response(response.body, { status: response.status, headers: output })
  } catch {
    return empty(503)
  }
}

async function boundedCommand(request: Request) {
  const stream = request.body?.getReader()
  if (!stream) return
  try {
    const bytes = new Uint8Array(1024)
    let size = 0
    while (true) {
      const chunk = await stream.read()
      if (chunk.done) break
      if (size + chunk.value.byteLength > bytes.byteLength) {
        void stream.cancel().catch(() => {})
        return
      }
      bytes.set(chunk.value, size)
      size += chunk.value.byteLength
    }
    return readCaptureCommand(JSON.parse(new TextDecoder().decode(bytes.subarray(0, size))))
  } catch {
    return
  } finally {
    stream.releaseLock()
  }
}

export async function GET(request: Request) {
  const selected = binding(request)
  if (selected instanceof Response) return selected
  const query = new URL(request.url).searchParams
  if (query.size === 1 && query.get("availability") === "1") return forward(selected, "/availability", undefined, true)
  if (request.headers.get(captureSessionHeader) !== selected.session) return empty(401)
  const requestId = query.get("request_id") ?? ""
  const revision = query.get("observed_revision") ?? ""
  if (query.size !== 2 || !captureRequestId.test(requestId) || !observationRevision.test(revision)) return empty(400)
  return forward(selected, "?" + new URLSearchParams({ request_id: requestId, observed_revision: revision }))
}

export async function POST(request: Request) {
  const selected = binding(request)
  if (selected instanceof Response) return selected
  const site = request.headers.get("Sec-Fetch-Site")
  if (request.headers.get("Origin") !== selected.origin || (site !== null && site !== "same-origin")) return empty(403)
  if (request.headers.get(captureSessionHeader) !== selected.session) return empty(401)
  if (new URL(request.url).search || request.headers.get("Content-Type")?.split(";")[0].trim().toLowerCase() !== "application/json") {
    return empty(400)
  }
  const command = await boundedCommand(request)
  if (!command) return empty(400)
  return forward(selected, "", JSON.stringify(command))
}
