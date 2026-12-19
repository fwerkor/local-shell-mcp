import type { OptimizedBuffer, Renderable } from "@opentui/core"
import { useMemo } from "react"
import { EmptyState, formatBytes } from "./components"
import { decodeImagePreviewPixels, drawClippedSuperSampleBuffer } from "./image-preview"
import { theme } from "./theme"
import type { FilePreview } from "./types"

export function ImagePreviewView({
  preview,
  title,
  fallbackBytes = 0,
}: {
  preview: FilePreview
  title: string
  fallbackBytes?: number
}) {
  const decoded = useMemo(
    () => decodeImagePreviewPixels(preview),
    [preview.rgba, preview.width, preview.height],
  )
  if (!decoded.ok) {
    return <EmptyState title={title} detail={decoded.detail} />
  }

  const { pixels, pixelWidth } = decoded
  const pixelHeight = decoded.pixelHeight
  const cellWidth = Number(preview.cell_width || pixelWidth * 2)
  const cellHeight = Number(preview.cell_height || Math.ceil(pixelHeight / 2))
  const sourceWidth = Number(preview.original_width || pixelWidth)
  const sourceHeight = Number(preview.original_height || pixelHeight)
  const drawPixels = function (this: Renderable, buffer: OptimizedBuffer) {
    drawClippedSuperSampleBuffer(buffer, this, pixels, pixelWidth)
  }

  return (
    <box
      style={{
        flexGrow: 1,
        minWidth: 0,
        minHeight: 0,
        overflow: "hidden",
        flexDirection: "column",
        alignItems: "center",
        justifyContent: "center",
      }}
    >
      <box
        style={{ width: cellWidth, height: cellHeight, flexShrink: 0 }}
        renderAfter={drawPixels}
      />
      <text
        fg={theme.faint}
        content={`${sourceWidth}×${sourceHeight} · ${formatBytes(Number(preview.bytes || fallbackBytes))}`}
      />
    </box>
  )
}
