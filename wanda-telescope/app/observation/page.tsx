"use client"

import Link from "next/link"
import { useEffect, useState } from "react"

import { Button } from "@/components/ui/button"
import { ObservationCapture } from "@/components/observation-capture"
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
  const measurements = [
    ["Node", archive.node],
    ["Recorded UTC", archive.capturedAt],
    ["Exposure", archive.exposure === null ? "Unknown" : `${archive.exposure.toLocaleString("en-US")} µs`],
    ["Analogue gain", archive.gain === null ? "Unknown" : `${archive.gain}×`],
    ["Image dimensions", `${archive.width} × ${archive.height} px`],
    ["Field of view", archive.fieldOfView ?? "Unknown"],
  ]
  if (archive.lens) measurements.push(["Lens", archive.lens])

  return (
    <div className="grid items-start gap-5 lg:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
      <figure className="overflow-hidden rounded-xl border border-border bg-card">
        {/* eslint-disable-next-line @next/next/no-img-element */}
        <img src={imageUrl} alt="Archived WANDA camera image" width={archive.width} height={archive.height}
          className="max-h-[66vh] w-full bg-black object-contain" />
        <figcaption className="flex flex-wrap items-center justify-between gap-3 px-4 py-3">
          <span className="text-base font-medium">{archive.simulated ? "Simulated capture" : "Recorded capture"}</span>
          <a href={imageUrl} download={`${archive.capture}.jpg`} className="text-base text-primary hover:underline">
            Download JPEG
          </a>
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
      </div>
    </div>
  )
}
