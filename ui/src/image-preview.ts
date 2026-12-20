import type { OptimizedBuffer, Renderable } from "@opentui/core"

export function decodeImagePreviewPixels(preview: {
  rgba?: string
  width?: number
  height?: number
}): { ok: true; pixels: Uint8Array; pixelWidth: number; pixelHeight: number } | { ok: false; detail: string } {
  const pixelWidth = Number(preview.width || 0)
  const pixelHeight = Number(preview.height || 0)
  let pixels: Uint8Array
  try {
    pixels = Uint8Array.from(Buffer.from(String(preview.rgba || ""), "base64"))
  } catch {
    return { ok: false, detail: "Invalid image preview data" }
  }
  if (!pixelWidth || !pixelHeight || pixels.byteLength !== pixelWidth * pixelHeight * 4) {
    return { ok: false, detail: "Invalid image preview dimensions" }
  }
  return { ok: true, pixels, pixelWidth, pixelHeight }
}

export function drawClippedSuperSampleBuffer(
  buffer: OptimizedBuffer,
  renderable: Pick<Renderable, "screenX" | "screenY" | "width" | "height">,
  pixels: Uint8Array,
  pixelWidth: number,
): void {
  if (renderable.width <= 0 || renderable.height <= 0) return

  buffer.pushScissorRect(
    renderable.screenX,
    renderable.screenY,
    renderable.width,
    renderable.height,
  )
  try {
    buffer.drawSuperSampleBuffer(
      renderable.screenX,
      renderable.screenY,
      pixels as never,
      pixels.byteLength,
      "rgba8unorm",
      pixelWidth * 4,
    )
  } finally {
    buffer.popScissorRect()
  }
}
