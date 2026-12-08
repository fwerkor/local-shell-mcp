import { describe, expect, test } from "bun:test"
import {
  DOUBLE_CLICK_WINDOW_MS,
  highlightedRowIndex,
  fileListKey,
  isDoubleClick,
  pathBreadcrumbs,
  selectionIndexForPath,
} from "./file-navigation"

describe("file pointer navigation", () => {
  test("requires two presses on the same item within the double-click window", () => {
    const first = { target: "src", at: 1_000 }
    expect(isDoubleClick(first, "src", 1_000 + DOUBLE_CLICK_WINDOW_MS)).toBe(true)
    expect(isDoubleClick(first, "tests", 1_100)).toBe(false)
    expect(isDoubleClick(first, "src", 1_000 + DOUBLE_CLICK_WINDOW_MS + 1)).toBe(false)
    expect(isDoubleClick(first, "src", 999)).toBe(false)
  })

  test("restores the clicked preview entry by its full path", () => {
    const entries = [
      { path: "src/index.ts" },
      { path: "src/components/index.ts" },
    ]
    expect(selectionIndexForPath(entries, "src/components/index.ts")).toBe(1)
    expect(selectionIndexForPath(entries, "src/missing.ts")).toBeNull()
  })

  test("does not highlight the first parent row when the current path is absent", () => {
    const entries = [{ path: "src" }, { path: "tests" }]
    expect(highlightedRowIndex(entries, "docs")).toBe(-1)
    expect(highlightedRowIndex(entries, "tests")).toBe(1)
  })
})

describe("file list keys", () => {
  test("refreshes a failed directory with r, and renames only when it loaded", () => {
    expect(fileListKey({ name: "r" }, { directoryUnavailable: true })).toBe("refresh")
    expect(fileListKey({ name: "r", shift: true }, { directoryUnavailable: true })).toBe("refresh")
    expect(fileListKey({ name: "r" }, { directoryUnavailable: false })).toBe("rename")
    expect(fileListKey({ name: "r", shift: true }, { directoryUnavailable: false })).toBe("refresh")
    expect(fileListKey({ name: "n" }, { directoryUnavailable: true })).toBeNull()
  })
})

describe("file path breadcrumbs", () => {
  test("builds workspace-relative breadcrumbs", () => {
    expect(pathBreadcrumbs("src/local_shell_mcp/ui_static")).toEqual([
      { label: ".", path: "." },
      { label: "src", path: "src" },
      { label: "local_shell_mcp", path: "src/local_shell_mcp" },
      { label: "ui_static", path: "src/local_shell_mcp/ui_static" },
    ])
  })

  test("builds absolute POSIX breadcrumbs", () => {
    expect(pathBreadcrumbs("/var/lib/lsm")).toEqual([
      { label: "/", path: "/" },
      { label: "var", path: "/var" },
      { label: "lib", path: "/var/lib" },
      { label: "lsm", path: "/var/lib/lsm" },
    ])
  })

  test("builds Windows drive and UNC breadcrumbs", () => {
    expect(pathBreadcrumbs("C:\\Users\\agent")).toEqual([
      { label: "C:\\", path: "C:\\" },
      { label: "Users", path: "C:\\Users" },
      { label: "agent", path: "C:\\Users\\agent" },
    ])
    expect(pathBreadcrumbs("\\\\server\\share\\folder")).toEqual([
      { label: "\\\\server\\share", path: "\\\\server\\share" },
      { label: "folder", path: "\\\\server\\share\\folder" },
    ])
  })
})
