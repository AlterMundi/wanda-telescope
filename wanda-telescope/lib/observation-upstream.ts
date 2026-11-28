export const privateObservationHeaders = { "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff" }

export function localObservationApi() {
  const port = process.env.WANDA_ARCHIVE_PORT
  return port && /^[1-9][0-9]{0,4}$/.test(port) && Number(port) <= 65535
    ? `http://127.0.0.1:${port}/api/observatory/v1` : null
}

export function homeSessionCookies(request: Request) {
  return request.headers.get("cookie")?.split(";").map(part => part.trim())
    .filter(part => part.startsWith("__Host-home=")) ?? []
}
