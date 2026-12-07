import { describe, expect, test } from "bun:test"
import { formatBytes } from "./components"

describe("formatBytes", () => {
  test("does not render NaN or Infinity as a size", () => {
    expect(formatBytes(Number.NaN)).toBe("—")
    expect(formatBytes(Number.POSITIVE_INFINITY)).toBe("—")
    expect(formatBytes(undefined)).toBe("—")
    expect(formatBytes(0)).toBe("0 B")
    expect(formatBytes(1536)).toBe("1.5 KiB")
  })
})
