"use strict"

const contentTypes = {
  "index.html": "text/html; charset=utf-8",
  "camera.css": "text/css; charset=utf-8",
  "camera.js": "text/javascript; charset=utf-8",
}

const policy = [
  "default-src 'none'",
  "script-src 'self'",
  "style-src 'self'",
  "img-src blob:",
  "media-src blob:",
  "connect-src 'none'",
  "base-uri 'none'",
  "form-action 'none'",
  "frame-ancestors 'none'",
].join("; ")

function send(request, response, status, body, headers = {}) {
  response.writeHead(status, {
    "Cache-Control": "private, no-store",
    "Content-Security-Policy": policy,
    "Permissions-Policy": "camera=(self), microphone=(), geolocation=()",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Type": "text/plain; charset=utf-8",
    ...headers,
  })
  response.end(request.method === "HEAD" ? undefined : body)
}

function createCameraHandler({ prefix, authenticate, files }) {
  if (!/^\/(?:[a-z0-9-]+\/)+$/.test(prefix) || typeof authenticate !== "function") {
    throw new TypeError("WANDA requires an explicit service path and a Home authentication check")
  }
  for (const file of Object.keys(contentTypes)) {
    if (!Buffer.isBuffer(files[file]) || files[file].length === 0) {
      throw new Error(`WANDA asset missing: ${file}`)
    }
  }

  return function handleCamera(request, response) {
    let pathname
    try {
      pathname = new URL(request.url, "http://localhost").pathname
    } catch {
      return false
    }
    const withoutSlash = pathname === prefix.slice(0, -1)
    if (!withoutSlash && !pathname.startsWith(prefix)) return false

    Promise.resolve().then(() => authenticate(request)).then(() => {
      if (request.method !== "GET" && request.method !== "HEAD") {
        send(request, response, 405, "Method not allowed", { Allow: "GET, HEAD" })
      } else if (withoutSlash) {
        send(request, response, 308, "", { Location: prefix })
      } else {
        const file = pathname.slice(prefix.length) || "index.html"
        if (!Object.hasOwn(contentTypes, file)) {
          send(request, response, 404, "Not found")
        } else {
          send(request, response, 200, files[file], { "Content-Type": contentTypes[file] })
        }
      }
    }, error => {
      const status = [401, 403].includes(error?.status) ? error.status : 503
      const message = status === 503
        ? "Home sign-in could not be verified. Try again shortly."
        : "Sign in to Homes with the account authorized for WANDA."
      send(request, response, status, message)
    })
    return true
  }
}

module.exports = { createCameraHandler }
