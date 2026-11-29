"use client"

import { useEffect, useRef, useState } from "react"
import { Button } from "@/components/ui/button"
import { captureSession, readCaptureCommand, requestCapture, type CaptureCommand, type CaptureOutcome } from "@/lib/capture-protocol"

const idle = { submitting: false, checking: false }

function finished(outcome?: CaptureOutcome) {
  return outcome?.kind === "completed" || outcome?.kind === "terminal"
}

export function ObservationCapture({ node, revision }: { node: string; revision: string }) {
  const [session, setSession] = useState<string>()
  const [command, setCommand] = useState<CaptureCommand>()
  const [outcome, setOutcome] = useState<CaptureOutcome>()
  const operations = useRef(idle)
  const [active, setActive] = useState(idle)
  const [tabOnly, setTabOnly] = useState(false)

  useEffect(() => {
    const controller = new AbortController()
    captureSession(node, controller.signal).then(value => {
      if (!value || controller.signal.aborted) return
      try {
        const saved = sessionStorage.getItem(`wanda-capture:${node}:${value}`)
        const prior = saved ? readCaptureCommand(JSON.parse(saved)) : undefined
        if (prior?.node_id === node) setCommand(prior)
      } catch {
        setTabOnly(true)
      }
      setSession(value)
    }).catch(() => {})
    return () => controller.abort()
  }, [node])

  if (!session) return null
  const storageKey = `wanda-capture:${node}:${session}`
  const stale = outcome?.kind === "stale"
  const terminal = finished(outcome)

  async function act(selected: CaptureCommand, submit: boolean) {
    if (!session) return
    const { submitting, checking } = operations.current
    if (checking || (submit && submitting)) return
    const operation = submit ? "submitting" : "checking"
    operations.current = { ...operations.current, [operation]: true }
    setActive(operations.current)
    if (submit) setOutcome(undefined)

    const result = await requestCapture(selected, session, submit)
    const next: CaptureOutcome = submitting && result.kind === "missing"
      ? { kind: "pending", message: "The request may still be starting. Check its status again." }
      : result
    if (next.kind === "stale") {
      try {
        sessionStorage.removeItem(storageKey)
      } catch {
        setTabOnly(true)
      }
    }
    setOutcome(previous => finished(previous) || (previous?.kind === "stale" && !finished(next)) ? previous : next)
    operations.current = { ...operations.current, [operation]: false }
    setActive(operations.current)
  }

  function start() {
    if (operations.current.submitting || operations.current.checking) return
    const selected = { node_id: node, request_id: crypto.randomUUID(), observed_revision: revision }
    try {
      sessionStorage.setItem(storageKey, JSON.stringify(selected))
    } catch {
      setTabOnly(true)
    }
    setCommand(selected)
    void act(selected, true)
  }

  return (
    <section aria-labelledby="remote-capture-heading" className="rounded-xl border border-border bg-card p-5">
      <h2 id="remote-capture-heading" className="text-lg font-semibold">Remote capture</h2>
      <p className="mt-2 text-sm text-muted-foreground">
        The node saves each still privately. The archive updates when its owner selects a capture.
      </p>
      <div className="mt-4 flex flex-wrap gap-2">
        {(!command || terminal) && <Button onClick={start} disabled={active.submitting || active.checking} className="min-h-11 text-base">
          Capture still
        </Button>}
        {command && !terminal && !stale && <>
          <Button variant="outline" disabled={active.checking} onClick={() => void act(command, false)} className="min-h-11 text-base">
            Check status
          </Button>
          {outcome?.kind === "missing" && !active.submitting && <Button variant="outline" disabled={active.checking}
            onClick={() => void act(command, true)} className="min-h-11 text-base">Retry same request</Button>}
        </>}
      </div>
      <div role="status" aria-live="polite" className="mt-3 space-y-2 break-words text-sm">
        {tabOnly && <p>Keep this page open to retain the request ID.</p>}
        {outcome?.kind === "completed" ? <>
          <p className="font-medium text-foreground">Capture saved</p>
          <p>Capture ID <span className="break-all font-mono">{outcome.receipt.capture}</span></p>
          <p>Observation revision <span className="break-all font-mono">{outcome.receipt.revision}</span></p>
        </> : <>
          {!terminal && !stale && active.checking && <p>Checking capture status…</p>}
          {outcome ? <p>{outcome.message}</p> : active.submitting ? <p>Submitting capture…</p> :
            command && <p>Check the retained request before taking another still.</p>}
        </>}
        {command && <details className="text-muted-foreground">
          <summary className="cursor-pointer">Request details</summary>
          <p className="mt-2">Request ID <span className="break-all font-mono">{command.request_id}</span></p>
          <p>Observed revision <span className="break-all font-mono">{command.observed_revision}</span></p>
        </details>}
      </div>
    </section>
  )
}
