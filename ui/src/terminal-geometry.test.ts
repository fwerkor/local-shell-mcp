import { describe, expect, test } from "bun:test"
import {
  DEFAULT_TERMINAL_CELL_ASPECT,
  parseTerminalCellAspect,
} from "./terminal-geometry"

describe("terminal cell geometry", () => {
  test("uses the native-terminal fallback for invalid environment values", () => {
    expect(parseTerminalCellAspect("2.75")).toBe(2.75)
    expect(parseTerminalCellAspect("not-a-number")).toBe(DEFAULT_TERMINAL_CELL_ASPECT)
    expect(parseTerminalCellAspect(undefined)).toBe(DEFAULT_TERMINAL_CELL_ASPECT)
  })
})
