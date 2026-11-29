"use client"

import { useEffect, useState } from "react"
import { Button } from "@/components/ui/button"

const id = /^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$/
const ascension = /^(?:[01][0-9]|2[0-4]):[0-5][0-9](?:\.[0-9]|:[0-5][0-9](?:\.[0-9]{4})?)?$/
const declination = /^[+-][0-9]{2}\*[0-5][0-9](?::[0-5][0-9](?:\.[0-9]{3})?)?$/

function object(value: unknown) {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : undefined
}

function readUtc(value: unknown) {
  if (typeof value === "string" && /(?:Z|\+00:00)$/.test(value) && Number.isFinite(Date.parse(value))) return value
}

function readSample(payload: unknown, node: string) {
  const envelope = object(payload)
  const data = object(envelope?.data)
  const mount = object(data?.mount)
  const coordinates = object(data?.reported_coordinates)
  const ra = coordinates?.ra
  const dec = coordinates?.declination
  const start = readUtc(data?.read_started_at_utc)
  const end = readUtc(data?.read_at_utc)
  const assembly = data?.assembly_id
  const provenance = data?.provenance
  const ttl = data?.valid_for_seconds
  const side = mount?.pier_side
  const park = mount?.park
  const error = mount?.error_code
  if (
    envelope?.success !== true || data?.schema !== "wanda.mount-readback-status/v1" ||
    data.node_id !== node || data.command_enabled !== false || mount?.geometry !== "gem" ||
    typeof assembly !== "string" || !id.test(assembly) || (provenance !== "simulated" && provenance !== "controller-reported") ||
    !start || !end || Date.parse(start) > Date.parse(end) || typeof ttl !== "number" || !Number.isFinite(ttl) || ttl <= 0 ||
    typeof ra !== "string" || !ascension.test(ra) || typeof dec !== "string" || !declination.test(dec) ||
    typeof mount.tracking !== "boolean" || typeof mount.goto_active !== "boolean" || typeof mount.at_home !== "boolean" ||
    typeof mount.homing !== "boolean" || (side !== null && side !== "east" && side !== "west") ||
    typeof park !== "string" || !["unparked", "parking", "parked", "failed"].includes(park) ||
    typeof error !== "number" || !Number.isSafeInteger(error) || error < 0
  ) throw new Error("Invalid mount readback")

  return { assembly, start, end, ttl, ra, dec, park, side: side === "east" ? "East" : side === "west" ? "West" : "Unknown",
    simulated: provenance === "simulated", tracking: mount.tracking, goTo: mount.goto_active,
    home: mount.homing ? "Homing" : mount.at_home ? "At home" : "Away from home", error }
}

type Display = { phase: "checking" | "unavailable" | "expired" } |
  { phase: "ready"; sample: ReturnType<typeof readSample> }

export function ObservationMount({ node }: { node: string }) {
  const [request, setRequest] = useState(0)
  const [display, setDisplay] = useState<Display | null>(null)

  useEffect(() => {
    const controller = new AbortController()
    const started = performance.now()
    const wallStart = Date.now()
    let timer: number | undefined
    let remaining: (() => number) | undefined

    function expire() {
      window.clearTimeout(timer)
      setDisplay({ phase: "expired" })
    }

    function recheck() {
      if (remaining && remaining() <= 0) expire()
    }

    function restore(event: PageTransitionEvent) {
      if (event.persisted && remaining) expire()
    }

    fetch("/observation-data/mount/readback", { cache: "no-store", signal: controller.signal }).then(async response => {
      if (controller.signal.aborted) return
      if (response.status === 404) {
        setDisplay(null)
        return
      }
      if (!response.ok) throw new Error("Mount unavailable")
      const sample = readSample(await response.json(), node)
      if (controller.signal.aborted) return
      // Charge the full request duration against the node's remaining sample life.
      const ttl = Math.min(sample.ttl * 1000, 2_147_483_647)
      remaining = () => ttl - Math.max(performance.now() - started, Date.now() - wallStart)
      const delay = remaining()
      if (delay <= 0) {
        expire()
        return
      }
      timer = window.setTimeout(expire, Math.ceil(delay))
      setDisplay({ phase: "ready", sample })
    }).catch(() => {
      if (!controller.signal.aborted) setDisplay({ phase: "unavailable" })
    })
    document.addEventListener("visibilitychange", recheck)
    window.addEventListener("pageshow", restore)
    return () => {
      controller.abort()
      window.clearTimeout(timer)
      document.removeEventListener("visibilitychange", recheck)
      window.removeEventListener("pageshow", restore)
    }
  }, [node, request])

  if (!display) return null
  const sample = display.phase === "ready" ? display.sample : undefined
  const values = sample && [
    ["Assembly", sample.assembly], ["Right ascension", sample.ra], ["Declination", sample.dec], ["Pier side", sample.side],
    ["Tracking", sample.tracking ? "On" : "Off"], ["GoTo", sample.goTo ? "In progress" : "Idle"],
    ["Home", sample.home], ["Park", sample.park], ["Controller error", sample.error ? `Code ${sample.error}` : "None reported"],
  ]

  return (
    <section aria-labelledby="mount-readback-heading" className="min-w-0 rounded-xl border border-border bg-card p-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2 id="mount-readback-heading" className="text-lg font-semibold">Mount readback</h2>
        <Button variant="outline" className="min-h-11 text-base" disabled={display.phase === "checking"}
          onClick={() => { setDisplay({ phase: "checking" }); setRequest(value => value + 1) }}>
          Check mount
        </Button>
      </div>
      {sample && values ? <>
        <p className="mt-3 text-sm text-muted-foreground">{sample.simulated ? "Simulated controller" : "Controller-reported sample"}</p>
        <dl className="mt-4 grid grid-cols-2 gap-3">
          {values.map(([label, value]) => (
            <div key={label} className="min-w-0">
              <dt className="text-sm text-muted-foreground">{label}</dt>
              <dd className="text-base [overflow-wrap:anywhere]">{value}</dd>
            </div>
          ))}
          <div className="col-span-2 min-w-0">
            <dt className="text-sm text-muted-foreground">Sample interval UTC</dt>
            <dd className="text-sm [overflow-wrap:anywhere]"><time dateTime={sample.start}>{sample.start}</time><br />
              <time dateTime={sample.end}>{sample.end}</time></dd>
          </div>
        </dl>
      </> : <p role="status" className="mt-3 text-sm text-muted-foreground">
        {display.phase === "checking" ? "Checking the mount…" : display.phase === "expired" ?
          "The mount sample has expired." : "A current mount readback is unavailable."}
      </p>}
    </section>
  )
}
