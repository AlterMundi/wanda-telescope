export const captureEndpoint = "/observation-capture"
export const captureSessionHeader = "Wanda-Capture-Session"
export const captureRequestId = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/
export const observationRevision = /^[a-f0-9]{64}$/
const observationId = /^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$/

export type CaptureCommand = { node_id: string; request_id: string; observed_revision: string }
export type CaptureReceipt = { capture: string; revision: string }
export type CaptureOutcome =
  | { kind: "completed"; receipt: CaptureReceipt }
  | { kind: "terminal" | "pending" | "missing" | "stale"; message: string }

function dataObject(value: unknown): Record<string, unknown> | undefined {
  if (value && typeof value === "object" && !Array.isArray(value)) return value as Record<string, unknown>
}

export function readCaptureCommand(value: unknown): CaptureCommand | undefined {
  const input = dataObject(value)
  if (!input || Object.keys(input).length !== 3) return
  const { node_id, request_id, observed_revision } = input
  if (typeof node_id === "string" && observationId.test(node_id) &&
      typeof request_id === "string" && captureRequestId.test(request_id) &&
      typeof observed_revision === "string" && observationRevision.test(observed_revision)) {
    return { node_id, request_id, observed_revision }
  }
}

export async function captureSession(node: string, signal: AbortSignal) {
  const response = await fetch(captureEndpoint + "?availability=1", { signal, cache: "no-store" })
  if (!response.ok) return
  const data = dataObject(dataObject(await response.json())?.data)
  const session = response.headers.get(captureSessionHeader)
  if (data?.schema === "wanda.capture-availability/v1" && data.node_id === node &&
      session && observationRevision.test(session)) return session
}

const terminalMessages = {
  camera_busy: "The camera was busy. This request did not take a still.",
  profile_unavailable: "The selected camera mode could not apply the capture settings.",
  profile_readback_failed: "The saved still fell outside the selected capture settings.",
  optics_readback_failed: "The saved still did not match the selected image mode or crop.",
  closed_unverified: "The node operator closed this request without a verified capture.",
} as const

const terminalCodes = new Map(Object.entries(terminalMessages).map(([code, message]) => ["CAPTURE_" + code.toUpperCase(), message]))
const unknown: CaptureOutcome = { kind: "pending", message: "The capture is unconfirmed. Check its status with the same request ID." }

function receipt(value: unknown, command: CaptureCommand): CaptureOutcome {
  const data = dataObject(value)
  if (data?.schema === "wanda.capture-receipt/v1" && data.state === "completed" &&
      data.node_id === command.node_id && data.request_id === command.request_id &&
      typeof data.capture_id === "string" && observationId.test(data.capture_id) &&
      typeof data.observation_revision === "string" && observationRevision.test(data.observation_revision)) {
    return { kind: "completed", receipt: { capture: data.capture_id, revision: data.observation_revision } }
  }
  return unknown
}

export async function requestCapture(command: CaptureCommand, session: string, submit: boolean): Promise<CaptureOutcome> {
  const headers = { [captureSessionHeader]: session }
  const query = new URLSearchParams({ request_id: command.request_id, observed_revision: command.observed_revision })
  try {
    const response = submit
      ? await fetch(captureEndpoint, { method: "POST", cache: "no-store",
        headers: { ...headers, "Content-Type": "application/json" }, body: JSON.stringify(command) })
      : await fetch(`${captureEndpoint}?${query}`, { headers, cache: "no-store" })
    if (response.status === 401 || response.status === 403) {
      return { kind: "pending", message: "Restore capture access to check this request." }
    }
    const envelope = dataObject(await response.json())
    if (!response.ok) {
      const code = envelope?.code
      if (response.status === 409 && code === "OBSERVATION_CHANGED") {
        return { kind: "stale", message: "The selected observation changed. Refresh before capturing." }
      }
      if (!submit && response.status === 404 && code === "CAPTURE_NOT_FOUND") {
        return { kind: "missing", message: "The journal has no entry for this request yet." }
      }
      const terminal = typeof code === "string" ? terminalCodes.get(code) : undefined
      return response.status === 409 && terminal ? { kind: "terminal", message: terminal } : unknown
    }
    if (envelope?.success !== true) return unknown
    if (submit) return receipt(envelope.data, command)
    const status = dataObject(envelope.data)
    if (status?.schema !== "wanda.capture-status/v1" || status.node_id !== command.node_id ||
      status.request_id !== command.request_id || status.observed_revision !== command.observed_revision) return unknown
    if (status.state === "completed") return receipt(status.receipt, command)
    if (status.state === "in_progress") return { kind: "pending", message: "The node is capturing the still." }
    if (typeof status.state === "string" && Object.hasOwn(terminalMessages, status.state)) {
      return { kind: "terminal", message: terminalMessages[status.state as keyof typeof terminalMessages] }
    }
    return unknown
  } catch {
    return unknown
  }
}
