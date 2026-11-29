import { cleanup, render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, expect, test, vi } from "vitest"
import { ObservationMount } from "./observation-mount"

const sample = {
  schema: "wanda.mount-readback-status/v1", node_id: "wanda-one", assembly_id: "mount-one", provenance: "simulated",
  command_enabled: false, read_started_at_utc: "2026-11-29T00:00:08Z", read_at_utc: "2026-11-29T00:00:09Z",
  valid_for_seconds: 60,
  mount: { geometry: "gem", tracking: true, goto_active: false, at_home: false, homing: false,
    pier_side: "east", park: "unparked", error_code: 0 },
  reported_coordinates: { ra: "12:34:56", declination: "+32*01:10" },
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

function data(overrides?: Partial<typeof sample>) {
  return Response.json({ success: true, data: { ...sample, ...overrides } })
}

test("shows the readback and expires it from the panel without polling", async () => {
  const upstream = vi.fn().mockResolvedValue(data({ valid_for_seconds: 0.35 }))
  vi.stubGlobal("fetch", upstream)
  render(<ObservationMount node="wanda-one" />)
  expect(await screen.findByText("Simulated controller")).toBeVisible()
  expect(screen.getByText("12:34:56")).toBeVisible()
  expect(screen.getByText(sample.read_started_at_utc)).toBeVisible()
  await screen.findByText("The mount sample has expired.")
  expect(screen.queryByText("12:34:56")).toBeNull()
  expect(upstream).toHaveBeenCalledTimes(1)
})

test("charges the entire request against remaining sample life", async () => {
  const clock = vi.spyOn(performance, "now").mockReturnValue(1_000)
  vi.stubGlobal("fetch", async () => {
    clock.mockReturnValue(3_000)
    return data({ valid_for_seconds: 1 })
  })
  render(<ObservationMount node="wanda-one" />)
  await screen.findByText("The mount sample has expired.")
  expect(screen.queryByText("12:34:56")).toBeNull()
})

test("manual refresh removes coordinates when the node can no longer serve a sample", async () => {
  const upstream = vi.fn().mockResolvedValueOnce(data()).mockResolvedValueOnce(new Response(null, { status: 503 }))
  vi.stubGlobal("fetch", upstream)
  render(<ObservationMount node="wanda-one" />)
  await screen.findByText("12:34:56")
  await userEvent.click(screen.getByRole("button", { name: "Check mount" }))
  await screen.findByText("A current mount readback is unavailable.")
  expect(screen.queryByText("12:34:56")).toBeNull()
})

test("unconfigured mount telemetry leaves the archive without a mount panel", async () => {
  const upstream = vi.fn().mockResolvedValue(new Response(null, { status: 404 }))
  vi.stubGlobal("fetch", upstream)
  render(<ObservationMount node="wanda-one" />)
  await waitFor(() => expect(upstream).toHaveBeenCalledTimes(1))
  expect(screen.queryByRole("heading", { name: "Mount readback" })).toBeNull()
})

test("refuses mount telemetry from a different node", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(data({ node_id: "different-node" })))
  render(<ObservationMount node="wanda-one" />)
  await screen.findByText("A current mount readback is unavailable.")
  expect(screen.queryByText("12:34:56")).toBeNull()
})
