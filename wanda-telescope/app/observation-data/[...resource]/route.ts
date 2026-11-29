import { homeSessionCookies, localObservationApi, privateObservationHeaders as privateHeaders } from "@/lib/observation-upstream"

const mediaName = /^[A-Za-z0-9][A-Za-z0-9._-]{0,79}\.jpg$/
const manifests = new Set(["status", "latest.json"])
const revisionHeader = "Wanda-Observation-Revision"

export async function GET(request: Request, { params }: { params: Promise<{ resource: string[] }> }) {
  const { resource } = await params
  const [first, second] = resource
  const mountReadback = resource.length === 2 && first === "mount" && second === "readback"
  if (!mountReadback && !(resource.length === 1 && manifests.has(first)) &&
      !(resource.length === 2 && first === "media" && mediaName.test(second))) {
    return new Response(null, { status: 404, headers: privateHeaders })
  }

  // A receiving operator selects the local protected archive app at runtime.
  const api = localObservationApi()
  if (!api) {
    return new Response(null, { status: 404, headers: privateHeaders })
  }

  const headers = new Headers()
  const cookies = homeSessionCookies(request)
  if (cookies.length > 1) return new Response(null, { status: 401, headers: privateHeaders })
  if (cookies.length === 1) headers.set("Cookie", cookies[0])
  if (!mountReadback) {
    for (const name of ["Range", "If-Range", "If-None-Match", revisionHeader]) {
      const value = request.headers.get(name)
      if (value) headers.set(name, value)
    }
  }

  try {
    const upstream = await fetch(
      `${api}/${resource.map(encodeURIComponent).join("/")}`,
      { headers, cache: "no-store", redirect: "error", signal: AbortSignal.timeout(5000) },
    )
    const responseHeaders = new Headers(privateHeaders)
    for (const name of ["Content-Type", "Content-Range", "Accept-Ranges", "ETag"]) {
      const value = upstream.headers.get(name)
      if (value) responseHeaders.set(name, value)
    }
    const servedRevision = upstream.headers.get(revisionHeader)
    if (!mountReadback && servedRevision && (upstream.ok || upstream.status === 304)) {
      responseHeaders.set(revisionHeader, servedRevision)
    }
    return new Response(upstream.body, { status: upstream.status, headers: responseHeaders })
  } catch {
    return new Response(null, { status: 503, headers: privateHeaders })
  }
}
