import { afterEach, beforeEach, expect, test, vi } from "vitest"
import { cleanup, render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { ObservationCapture } from "./observation-capture"

const node = "wanda-01"
const revision = "a".repeat(64)
const scope = "c".repeat(64)
const requestId = "first-exact-request"
const input = { node_id: node, request_id: requestId, observed_revision: revision }
const upstream = vi.fn()

const complete = {
  schema: "wanda.capture-receipt/v1", state: "completed", node_id: node, request_id: requestId,
  capture_id: "pi-selected-capture", observation_revision: "b".repeat(64),
}

const available = () => Response.json({ success: true, data: { schema: "wanda.capture-availability/v1", node_id: node } },
  { headers: { "Wanda-Capture-Session": scope } })

beforeEach(() => {
  sessionStorage.clear()
  vi.stubGlobal("fetch", upstream)
  vi.stubGlobal("crypto", { randomUUID: () => requestId })
  upstream.mockReset()
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

test("a disconnected write keeps its original identity and reload uses a status read", async () => {
  const user = userEvent.setup()
  upstream.mockResolvedValueOnce(available()).mockRejectedValueOnce(new Error("connection lost"))
  const view = render(<ObservationCapture node={node} revision={revision} />)
  await user.click(await screen.findByRole("button", { name: "Capture still" }))
  await screen.findByText("The capture is unconfirmed. Check its status with the same request ID.")
  expect(JSON.parse(upstream.mock.calls[1][1].body)).toEqual(input)
  view.unmount()
  upstream.mockResolvedValueOnce(available()).mockResolvedValueOnce(Response.json({
    success: true,
    data: { ...input, schema: "wanda.capture-status/v1", state: "completed", receipt: complete },
  }))
  render(<ObservationCapture node={node} revision={"d".repeat(64)} />)
  await user.click(await screen.findByRole("button", { name: "Check status" }))
  expect(await screen.findByText("Capture saved")).toBeVisible()
  expect(screen.getByText("pi-selected-capture")).toBeVisible()
  expect(upstream.mock.calls[3][0]).toContain(`request_id=${requestId}&observed_revision=${revision}`)
  expect(upstream.mock.calls.filter(call => call[1].method === "POST")).toHaveLength(1)
})

test("a read-only response never exposes the capture form", async () => {
  upstream.mockResolvedValueOnce(new Response(null, { status: 403 }))
  render(<ObservationCapture node={node} revision={revision} />)
  await waitFor(() => expect(upstream).toHaveBeenCalledTimes(1))
  expect(screen.queryByRole("button", { name: "Capture still" })).toBeNull()
})

test("an explicit retry after a missing journal entry preserves the original payload", async () => {
  const user = userEvent.setup()
  sessionStorage.setItem(`wanda-capture:${node}:${scope}`, JSON.stringify(input))
  upstream.mockResolvedValueOnce(available()).mockResolvedValueOnce(Response.json({ code: "CAPTURE_NOT_FOUND" }, { status: 404 }))
  upstream.mockResolvedValueOnce(Response.json({ success: true, data: complete }, { status: 201 }))
  render(<ObservationCapture node={node} revision={"d".repeat(64)} />)
  await user.click(await screen.findByRole("button", { name: "Check status" }))
  expect(upstream.mock.calls.filter(call => call[1].method === "POST")).toHaveLength(0)
  await user.click(await screen.findByRole("button", { name: "Retry same request" }))
  expect(await screen.findByText("Capture saved")).toBeVisible()
  expect(JSON.parse(upstream.mock.calls[2][1].body)).toEqual(input)
})

test.each(["submit", "read"])("a mismatched imaging profile is terminal on %s", async (operation) => {
  const user = userEvent.setup()
  upstream.mockResolvedValueOnce(available())
  if (operation === "submit") {
    upstream.mockResolvedValueOnce(Response.json({ code: "CAPTURE_OPTICS_READBACK_FAILED" }, { status: 409 }))
  } else {
    sessionStorage.setItem(`wanda-capture:${node}:${scope}`, JSON.stringify(input))
    upstream.mockResolvedValueOnce(Response.json({
      success: true,
      data: { ...input, schema: "wanda.capture-status/v1", state: "optics_readback_failed" },
    }))
  }
  render(<ObservationCapture node={node} revision={revision} />)
  await user.click(await screen.findByRole("button", { name: operation === "submit" ? "Capture still" : "Check status" }))
  expect(await screen.findByText("The saved still did not match the selected image mode or crop.")).toBeVisible()
  expect(screen.queryByRole("button", { name: "Retry same request" })).toBeNull()
  expect(upstream.mock.calls.filter(call => call[1].method === "POST")).toHaveLength(operation === "submit" ? 1 : 0)
})
