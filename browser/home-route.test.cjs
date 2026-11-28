"use strict"

const assert = require("node:assert/strict")
const { readFileSync } = require("node:fs")
const { createServer } = require("node:http")
const { join } = require("node:path")
const { test } = require("node:test")
const { createCameraHandler } = require("./home-route.cjs")

test("Home authentication protects the page and every asset", async () => {
  const prefix = "/workshop/wanda-camera/"
  const files = Object.fromEntries(["index.html", "camera.js", "camera.css"].map(
    name => [name, readFileSync(join(__dirname, name))]
  ))
  const handler = createCameraHandler({
    prefix,
    files,
    authenticate(request) {
      const actor = request.headers["x-fixture-actor"]
      if (actor === "paired") return
      throw Object.assign(new Error("denied"), { status: actor ? 403 : 401 })
    },
  })
  const server = createServer((request, response) => {
    if (!handler(request, response)) response.writeHead(418).end()
  })
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve))
  const origin = `http://127.0.0.1:${server.address().port}`
  const paired = { headers: { "x-fixture-actor": "paired" } }
  try {
    for (const file of Object.keys(files)) {
      assert.equal((await fetch(origin + prefix + file)).status, 401)
      const other = await fetch(origin + prefix + file, {
        headers: { "x-fixture-actor": "other" },
      })
      assert.equal(other.status, 403)

      const response = await fetch(origin + prefix + file, paired)
      assert.equal(response.status, 200)
      assert.equal(response.headers.get("Cache-Control"), "private, no-store")
      assert.equal(response.headers.get("Permissions-Policy"), "camera=(self), microphone=(), geolocation=()")
      assert.match(response.headers.get("Content-Security-Policy"), /connect-src 'none'.*frame-ancestors 'none'/)
      assert.deepEqual(Buffer.from(await response.arrayBuffer()), files[file])
    }
    const redirect = await fetch(origin + prefix.slice(0, -1), { ...paired, redirect: "manual" })
    assert.equal(redirect.status, 308)
    assert.equal(redirect.headers.get("Location"), prefix)
    assert.equal((await fetch(origin + prefix + "something-else", paired)).status, 404)
    assert.equal((await fetch(origin + prefix, { ...paired, method: "POST" })).status, 405)
    assert.equal((await fetch(origin + "/workshop/another-work/", paired)).status, 418)
    const head = await fetch(origin + prefix, { ...paired, method: "HEAD" })
    assert.equal(head.status, 200)
    assert.equal(await head.text(), "")
  } finally {
    await new Promise(resolve => server.close(resolve))
  }
})
