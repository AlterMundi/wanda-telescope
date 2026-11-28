const archiveRoot = "/api/observatory/v1"
const mediaName = /^[A-Za-z0-9][A-Za-z0-9._-]{0,79}\.jpg$/
const manifests = new Set(["status", "latest.json"])
const privateHeaders = { "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff" }

export async function GET(request: Request, { params }: { params: Promise<{ resource: string[] }> }) {
  const { resource } = await params
  const [first, second] = resource
  if (!(resource.length === 1 && manifests.has(first)) &&
      !(resource.length === 2 && first === "media" && mediaName.test(second))) {
    return new Response(null, { status: 404, headers: privateHeaders })
  }

  // A receiving operator selects the local protected archive app at runtime.
  const port = process.env.WANDA_ARCHIVE_PORT
  if (!port || !/^[1-9][0-9]{0,4}$/.test(port) || Number(port) > 65535) {
    return new Response(null, { status: 404, headers: privateHeaders })
  }

  const headers = new Headers()
  const cookie = request.headers.get("cookie")?.split(";").map(part => part.trim())
    .find(part => part.startsWith("__Host-home="))
  if (cookie) headers.set("Cookie", cookie)
  for (const name of ["Range", "If-Range", "If-None-Match"]) {
    const value = request.headers.get(name)
    if (value) headers.set(name, value)
  }

  try {
    const upstream = await fetch(
      `http://127.0.0.1:${port}${archiveRoot}/${resource.map(encodeURIComponent).join("/")}`,
      { headers, cache: "no-store", redirect: "error", signal: AbortSignal.timeout(5000) },
    )
    const responseHeaders = new Headers(privateHeaders)
    for (const name of ["Content-Type", "Content-Range", "Accept-Ranges", "ETag"]) {
      const value = upstream.headers.get(name)
      if (value) responseHeaders.set(name, value)
    }
    return new Response(upstream.body, { status: upstream.status, headers: responseHeaders })
  } catch {
    return new Response(null, { status: 503, headers: privateHeaders })
  }
}
