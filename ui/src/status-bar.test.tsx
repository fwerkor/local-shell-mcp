import { expect, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { StatusBar, statusDotColor } from "./status-bar"
import { theme } from "./theme"

test("status dot follows connection state", () => {
  expect(statusDotColor("Ready · 3 machines")).toBe(theme.green)
  expect(statusDotColor("Dashboard ready")).toBe(theme.green)
  expect(statusDotColor("Connecting to local-shell-mcp…")).toBe(theme.yellow)
  expect(statusDotColor("Connection failed: machine list unavailable")).toBe(theme.red)
})

test("long status messages leave the online count and brand on the same row", async () => {
  for (const width of [45, 60, 89, 90, 100]) {
    const setup = await testRender(
      <StatusBar width={width} online={123} status={"文件读取失败".repeat(14)} />,
      { width, height: 2 },
    )
    try {
      await act(async () => { await setup.renderOnce() })
      const rows = setup.captureCharFrame().split("\n").map(line => line.trim()).filter(Boolean)
      expect(rows).toHaveLength(1)
      expect(rows[0]).toContain("123 online")
      expect(rows[0]).toContain("文件读取失败")
      expect(rows[0]).toContain("…")
      if (width >= 90) expect(rows[0]).toEndWith("local-shell-mcp")
    } finally {
      await act(async () => setup.renderer.destroy())
    }
  }
})
