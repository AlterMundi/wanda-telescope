"use client"
import { useState } from "react"
import { Button } from "@/components/ui/button"
import { Histogram } from "@/components/histogram"
import { FocusAssist } from "@/components/focus-assist"

interface ImagePreviewProps {
  showHistogram: boolean
  showFocusAssist: boolean
}

export function ImagePreview({ showHistogram, showFocusAssist }: ImagePreviewProps) {
  const [attempt, setAttempt] = useState(0)
  const [failed, setFailed] = useState(false)

  return (
    <div className="relative flex-1 bg-black">
      <div className="flex h-full items-center justify-center p-4">
        {failed ? (
          <div className="space-y-3 p-4 text-center text-sm text-foreground">
            <p role="status">Camera feed unavailable.</p>
            <Button variant="secondary" onClick={() => { setFailed(false); setAttempt(attempt + 1) }}>
              Retry preview
            </Button>
          </div>
        ) : (
          // The browser renders this multipart stream directly.
          // eslint-disable-next-line @next/next/no-img-element
          <img
            src={attempt === 0 ? "/video_feed" : `/video_feed?retry=${attempt}`}
            alt="Telescope view"
            width={1280}
            height={720}
            className="aspect-video max-h-full max-w-full rounded-lg object-contain"
            onError={() => setFailed(true)}
          />
        )}
      </div>

      {showHistogram && (
        <div className="absolute right-4 top-4">
          <Histogram />
        </div>
      )}

      {showFocusAssist && (
        <div className="absolute left-4 top-4">
          <FocusAssist />
        </div>
      )}
    </div>
  )
}
