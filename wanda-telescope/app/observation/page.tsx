"use client"

import Link from "next/link"
import { useEffect, useState } from "react"

import { Button } from "@/components/ui/button"
import { ObservationCapture } from "@/components/observation-capture"
import { ObservationMount } from "@/components/observation-mount"
import { loadArchivedObservation } from "@/lib/archived-observation"

type Archive = Awaited<ReturnType<typeof loadArchivedObservation>>
type Display = { phase: "loading" } | { phase: "error"; message: string } |
  { phase: "ready"; archive: Archive; imageUrl: string }

export default function ObservationPage() {
  const [request, setRequest] = useState(0)
  const [display, setDisplay] = useState<Display>({ phase: "loading" })

  useEffect(() => {
    const controller = new AbortController()
    let imageUrl: string | undefined
    loadArchivedObservation(controller.signal).then(archive => {
      if (controller.signal.aborted) return
      imageUrl = URL.createObjectURL(archive.jpeg)
      setDisplay({ phase: "ready", archive, imageUrl })
    }).catch(error => {
      if (controller.signal.aborted) return
      setDisplay({
        phase: "error",
        message: error instanceof Error ? error.message : "Could not load the archived observation.",
      })
    })
    return () => {
      controller.abort()
      if (imageUrl) URL.revokeObjectURL(imageUrl)
    }
  }, [request])

  function refresh() {
    setDisplay({ phase: "loading" })
    setRequest(value => value + 1)
  }

  return (
    <main className="mx-auto min-h-screen max-w-6xl px-4 py-8 text-foreground sm:px-6">
      <Link href="/" className="text-base text-primary hover:underline">Telescope control</Link>
      <div className="mb-6 mt-5 flex flex-wrap items-center justify-between gap-4">
        <h1 className="text-3xl font-semibold">Archived observation</h1>
        <Button variant="outline" onClick={refresh} disabled={display.phase === "loading"} className="text-base">
          Refresh
        </Button>
      </div>
      <div aria-live="polite" role="status">
        {display.phase === "loading" && <p>Checking the archived observation…</p>}
        {display.phase === "error" && <p>{display.message}</p>}
      </div>
      {display.phase === "ready" && <ObservationDetails archive={display.archive} imageUrl={display.imageUrl} />}
    </main>
  )
}

function ObservationDetails({ archive, imageUrl }: { archive: Archive; imageUrl: string }) {
  const [showHorizon, setShowHorizon] = useState(false)
  const measurements = [
    ["Node", archive.node],
    ["Recorded UTC", archive.capturedAt],
    ["Exposure", archive.exposure === null ? "Unknown" : `${archive.exposure.toLocaleString("en-US")} µs`],
    ["Analogue gain", archive.gain === null ? "Unknown" : `${archive.gain}×`],
    ["Image dimensions", `${archive.width} × ${archive.height} px`],
    ["Field of view", archive.fieldOfView ?? "Unknown"],
  ]
  if (archive.lens) measurements.push(["Lens", archive.lens])
  const horizon = archive.horizon
  const visible = horizon?.samples.filter(sample => sample.point !== null) ?? []
  const outside = horizon?.samples.filter(sample => sample.state === "outside_bracket").length ?? 0
  const projection = horizon?.projection
  const checkError = projection && projection.error > 0 && projection.error < 0.01 ? "<0.01" :
    projection?.error.toLocaleString("en-US", { maximumFractionDigits: 2 })
  let northMark: [number, number] | null = null
  if (horizon && projection) {
    const [x, y] = horizon.zenith
    const angle = Math.PI * projection.north / 180
    const dx = Math.cos(angle)
    const dy = Math.sin(angle)
    const xEdge = Math.abs(dx) < 1e-12 ? Infinity : (dx < 0 ? -x : archive.width - 1 - x) / dx
    const yEdge = Math.abs(dy) < 1e-12 ? Infinity : (dy < 0 ? -y : archive.height - 1 - y) / dy
    const distance = 0.4 * Math.min(xEdge, yEdge)
    if (distance > 0) northMark = [x + dx * distance, y + dy * distance]
  }

  function position([x, y]: [number, number]) {
    return { left: `${100 * (x + 0.5) / archive.width}%`, top: `${100 * (y + 0.5) / archive.height}%` }
  }

  return (
    <div className="grid items-start gap-5 lg:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
      <figure className="overflow-hidden rounded-xl border border-border bg-card">
        <div className="bg-black">
          <div className="relative mx-auto" style={{ width: `min(100%, ${66 * archive.width / archive.height}vh)` }}>
            {/* eslint-disable-next-line @next/next/no-img-element */}
            <img src={imageUrl} alt="Archived WANDA camera image" width={archive.width} height={archive.height}
              className="block h-auto w-full" />
            {horizon && showHorizon && (
              <div className="pointer-events-none absolute inset-0" aria-hidden="true" data-horizon-overlay>
                <span className="absolute size-4 -translate-x-1/2 -translate-y-1/2 border-2 border-amber-300 outline outline-1 outline-black"
                  data-zenith style={position(horizon.zenith)} />
                {visible.map(({ bearing, point }) => point && (
                  <span key={bearing} data-horizon-bearing={bearing}
                    className="absolute size-3 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-cyan-200 outline outline-1 outline-black"
                    style={position(point)} />
                ))}
                {northMark && (
                  <span data-true-north style={position(northMark)}
                    className="absolute min-w-6 -translate-x-1/2 -translate-y-1/2 rounded-full border border-white bg-black px-1 text-center text-base font-semibold text-white">N</span>
                )}
              </div>
            )}
          </div>
        </div>
        <figcaption className="flex flex-wrap items-center justify-between gap-3 px-4 py-3">
          <span className="text-base font-medium">{archive.simulated ? "Simulated capture" : "Recorded capture"}</span>
          {horizon && (
            <Button type="button" variant="outline" className="min-h-11 text-base" aria-pressed={showHorizon}
              onClick={() => setShowHorizon(value => !value)}>
              Horizon samples
            </Button>
          )}
          <a href={imageUrl} download={`${archive.capture}.jpg`} className="text-base text-primary hover:underline">
            Download JPEG
          </a>
          {horizon && showHorizon && (
            <div className="w-full space-y-2 text-sm">
              <p>{visible.length} of 8 bearings show the horizon. {outside} outside the surveyed field. {8 - visible.length - outside} unconfirmed.</p>
              <div className="flex flex-wrap gap-x-4 gap-y-2">
                <span className="flex items-center gap-2"><span aria-hidden="true" className="size-3 border-2 border-amber-700 dark:border-amber-300" /> Zenith</span>
                <span className="flex items-center gap-2"><span aria-hidden="true" className="size-3 rounded-full border-2 border-cyan-700 dark:border-cyan-200" /> Visible horizon</span>
                {projection && <span>True north direction{northMark ? " (N)" : ""} · {projection.projection}, {checkError} px max check error</span>}
              </div>
            </div>
          )}
        </figcaption>
      </figure>
      <div className="grid min-w-0 gap-5">
        <ObservationCapture key={archive.node} node={archive.node} revision={archive.revision} />
        <section aria-label="Observation metadata" className="rounded-xl border border-border bg-card p-5">
          <dl className="grid gap-4 sm:grid-cols-2 lg:grid-cols-1">
            {measurements.map(([label, value]) => (
              <div key={label}>
                <dt className="text-sm text-muted-foreground">{label}</dt>
                <dd className="text-base [overflow-wrap:anywhere]">{value}</dd>
              </div>
            ))}
          </dl>
          <details className="mt-5 border-t border-border pt-4">
            <summary className="cursor-pointer text-base">Capture identifiers</summary>
            <dl className="mt-3 space-y-3">
              <div><dt className="text-sm text-muted-foreground">Capture ID</dt>
                <dd className="break-all text-sm">{archive.capture}</dd></div>
              <div><dt className="text-sm text-muted-foreground">Manifest revision</dt>
                <dd className="break-all text-sm">{archive.revision}</dd></div>
              <div><dt className="text-sm text-muted-foreground">JPEG SHA-256</dt>
                <dd className="break-all text-sm">{archive.imageDigest}</dd></div>
            </dl>
          </details>
        </section>
        <ObservationMount key={archive.node} node={archive.node} />
      </div>
    </div>
  )
}
