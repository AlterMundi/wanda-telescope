"use client"

import { useCallback, useEffect, useMemo, useState } from "react"
import { Button } from "@/components/ui/button"
import { Slider } from "@/components/ui/slider"
import { Switch } from "@/components/ui/switch"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible"
import { ChevronDown } from "lucide-react"
import {
  ApiClientError,
  type CameraStatus,
  getCameraStatus,
  triggerCapture,
  updateCameraSettings,
} from "@/lib/api-client"
import { useWebSocket } from "@/lib/hooks/useWebSocket"

const cameraSources = {
  usb: "USB camera",
  pi: "Raspberry Pi camera",
  mock: "Simulated camera",
  unknown: "Camera",
}

interface CaptureEventPayload {
  capture_status?: string
  error?: string
  progress?: number
}

export function CameraControls() {
  const [exposure, setExposure] = useState([1.0])
  const [iso, setIso] = useState([800])
  const [_intensity, setIntensity] = useState([1.0])
  const [nightVision, setNightVision] = useState(false)
  const [saveRaw, setSaveRaw] = useState(false)
  const [source, setSource] = useState<CameraStatus["source"]>("unknown")
  const [manualControls, setManualControls] = useState(true)
  const [rawCapture, setRawCapture] = useState(true)
  const [captureStatus, setCaptureStatus] = useState("Idle")
  const [isCapturing, setIsCapturing] = useState(false)
  const { socket, isConnected, isReconnecting, connectionAttempts } = useWebSocket("/ws/camera")

  const connectionLabel = useMemo(() => {
    if (isConnected) return "Connected"
    if (isReconnecting) return `Reconnecting (${connectionAttempts})`
    return "Disconnected"
  }, [connectionAttempts, isConnected, isReconnecting])

  const applyCameraStatus = useCallback((data: Partial<CameraStatus>) => {
    if (typeof data.exposure_seconds === "number") setExposure([Number(data.exposure_seconds.toFixed(1))])
    if (typeof data.iso === "number") setIso([data.iso])
    if (typeof data.night_vision_mode === "boolean") setNightVision(data.night_vision_mode)
    if (typeof data.night_vision_intensity === "number") setIntensity([data.night_vision_intensity])
    if (typeof data.save_raw === "boolean") setSaveRaw(data.save_raw)
    if (typeof data.supports_manual_controls === "boolean") setManualControls(data.supports_manual_controls)
    if (typeof data.supports_raw === "boolean") setRawCapture(data.supports_raw)
    if (data.source) setSource(data.source)
    if (data.capture_status) setCaptureStatus(data.capture_status)
  }, [])

  useEffect(() => {
    let active = true
    getCameraStatus()
      .then((status) => { if (active) applyCameraStatus(status) })
      .catch(() => { if (active) setCaptureStatus("Camera unavailable") })
    return () => { active = false }
  }, [applyCameraStatus])

  useEffect(() => {
    if (!socket) return

    const handleCaptureStart = () => {
      setIsCapturing(true)
      setCaptureStatus("Capturing...")
    }

    const handleCaptureComplete = (payload: CaptureEventPayload) => {
      setIsCapturing(false)
      setCaptureStatus(payload.capture_status || "Completed")
    }

    const handleCaptureError = (payload: CaptureEventPayload) => {
      setIsCapturing(false)
      setCaptureStatus(`Error: ${payload.error ?? "unknown"}`)
    }

    socket.on("status", applyCameraStatus)
    socket.on("capture_start", handleCaptureStart)
    socket.on("capture_complete", handleCaptureComplete)
    socket.on("capture_error", handleCaptureError)

    return () => {
      socket.off("status", applyCameraStatus)
      socket.off("capture_start", handleCaptureStart)
      socket.off("capture_complete", handleCaptureComplete)
      socket.off("capture_error", handleCaptureError)
    }
  }, [applyCameraStatus, socket])

  const handleExposureChange = async (value: number[]) => {
    setExposure(value)
    try {
      await updateCameraSettings({ exposure_seconds: value[0] })
    } catch (error) {
      console.error("Failed to update exposure", error)
    }
  }

  const handleIsoChange = async (value: number[]) => {
    setIso(value)
    try {
      await updateCameraSettings({ iso: value[0] })
    } catch (error) {
      console.error("Failed to update ISO", error)
    }
  }

  const _handleIntensityChange = async (value: number[]) => {
    setIntensity(value)
    try {
      await updateCameraSettings({ night_vision_intensity: value[0] })
    } catch (error) {
      console.error("Failed to update night vision intensity", error)
    }
  }

  const handleNightVisionChange = async (value: boolean) => {
    setNightVision(value)
    try {
      await updateCameraSettings({ night_vision_mode: value })
    } catch (error) {
      console.error("Failed to update night vision mode", error)
    }
  }

  const handleSaveRawChange = async (value: boolean) => {
    setSaveRaw(value)
    try {
      await updateCameraSettings({ save_raw: value })
    } catch (error) {
      console.error("Failed to update save raw", error)
    }
  }

  const handleCapture = async () => {
    try {
      setIsCapturing(true)
      setCaptureStatus("Capturing...")
      const result = await triggerCapture()
      setCaptureStatus(result.capture_status)
    } catch (error) {
      const errorMessage =
        error instanceof ApiClientError ? error.message : "Capture failed"
      console.error("Capture failed", error)
      setCaptureStatus(errorMessage)
    } finally {
      setIsCapturing(false)
    }
  }

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-md bg-muted/40 px-4 py-2 text-sm">
        <span role="status">{cameraSources[source ?? "unknown"]} · Status: {captureStatus}</span>
        <span className="text-muted-foreground">WebSocket: {connectionLabel}</span>
      </div>

      <Button onClick={handleCapture} disabled={isCapturing} className="w-full">
        {isCapturing ? "Capturing..." : "Capture Image"}
      </Button>

      {manualControls ? (
        <>
          <Collapsible defaultOpen>
            <CollapsibleTrigger className="flex w-full items-center justify-between rounded-md border border-border bg-secondary/40 px-6 py-3 text-foreground transition-colors hover:bg-secondary/60">
              <span className="text-sm font-medium">Exposure Settings</span>
              <ChevronDown className="h-4 w-4 text-primary transition-transform duration-200 data-[state=open]:rotate-180" />
            </CollapsibleTrigger>
            <CollapsibleContent className="space-y-6 px-6 pb-6 pt-2">
              <div className="space-y-3">
                <div className="flex items-center justify-between">
                  <Label id="exposure-label" htmlFor="exposure-time" className="text-sm">Exposure Time</Label>
                  <div className="flex items-center gap-2">
                    <Input
                      type="number"
                      id="exposure-time"
                      value={exposure[0]}
                      onChange={(e) => handleExposureChange([Number.parseFloat(e.target.value)])}
                      className="h-7 w-20 text-right text-sm"
                      step="0.1"
                      min="0.1"
                      max="230"
                    />
                    <span className="text-sm text-muted-foreground">s</span>
                  </div>
                </div>
                <Slider aria-labelledby="exposure-label" value={exposure} onValueChange={handleExposureChange} min={0.1} max={230} step={0.1} className="w-full" />
                <p className="text-xs text-muted-foreground">Range: 0.1s - 230s</p>
              </div>

              <div className="grid gap-2 sm:grid-cols-3">
                <Button variant="outline" size="sm" onClick={() => handleExposureChange([0.5])} className="whitespace-normal text-sm">
                  Bright Objects
                </Button>
                <Button variant="outline" size="sm" onClick={() => handleExposureChange([30])} className="whitespace-normal text-sm">
                  Deep Sky
                </Button>
                <Button variant="outline" size="sm" onClick={() => handleExposureChange([180])} className="whitespace-normal text-sm">
                  Long Exposure
                </Button>
              </div>
            </CollapsibleContent>
          </Collapsible>

          <Collapsible defaultOpen>
            <CollapsibleTrigger className="flex w-full items-center justify-between rounded-md border border-border bg-secondary/40 px-6 py-3 text-foreground transition-colors hover:bg-secondary/60">
              <span className="text-sm font-medium">ISO Sensitivity</span>
              <ChevronDown className="h-4 w-4 text-primary transition-transform duration-200 data-[state=open]:rotate-180" />
            </CollapsibleTrigger>
            <CollapsibleContent className="space-y-6 px-6 pb-6 pt-2">
              <div className="space-y-3">
                <div className="flex items-center justify-between">
                  <Label className="text-sm">ISO</Label>
                    <Input
                      type="number"
                      value={iso[0]}
                      onChange={(e) => handleIsoChange([Number.parseInt(e.target.value)])}
                      className="h-7 w-20 text-right text-sm"
                      step="100"
                      min="100"
                      max="1600"
                    />
                </div>
                <Slider value={iso} onValueChange={handleIsoChange} min={100} max={1600} step={100} className="w-full" />
                <p className="text-xs text-muted-foreground">Range: 100 - 1600</p>
              </div>
            </CollapsibleContent>
          </Collapsible>

        </>
      ) : (
        <p className="text-sm text-muted-foreground">The camera manages exposure and ISO automatically.</p>
      )}

      <Collapsible>
        <CollapsibleTrigger className="flex w-full items-center justify-between rounded-md border border-border bg-secondary/40 px-6 py-3 text-foreground transition-colors hover:bg-secondary/60">
          <span className="text-sm font-medium">Advanced Options</span>
          <ChevronDown className="h-4 w-4 text-primary transition-transform duration-200 data-[state=open]:rotate-180" />
        </CollapsibleTrigger>
        <CollapsibleContent className="space-y-4 px-6 pb-6 pt-2">
          <div className="flex items-center justify-between">
            <div className="space-y-0.5">
              <Label className="text-sm">Night Vision Mode</Label>
              <p className="text-xs text-muted-foreground">Red light interface</p>
            </div>
            <Switch checked={nightVision} onCheckedChange={handleNightVisionChange} />
          </div>

          {rawCapture && (
            <div className="flex items-center justify-between">
              <div className="space-y-0.5">
                <Label className="text-sm">Save RAW Files</Label>
                <p className="text-xs text-muted-foreground">Uncompressed format</p>
              </div>
              <Switch checked={saveRaw} onCheckedChange={handleSaveRawChange} />
            </div>
          )}
        </CollapsibleContent>
      </Collapsible>
    </div>
  )
}
