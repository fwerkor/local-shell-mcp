/** Decode a base64 RGBA preview. Returns null when the payload is not a full frame. */
export function previewPixels(rgba: string | undefined, width: number | undefined, height: number | undefined): Uint8ClampedArray<ArrayBuffer> | null {
  if (!rgba || width === undefined || height === undefined || !Number.isInteger(width) || !Number.isInteger(height) || width <= 0 || height <= 0) return null;
  const expected = width * height * 4;
  if (!Number.isSafeInteger(expected)) return null;
  let decoded: string;
  try { decoded = atob(rgba); } catch { return null; }
  if (decoded.length !== expected) return null;
  return Uint8ClampedArray.from(decoded, (char) => char.charCodeAt(0));
}
