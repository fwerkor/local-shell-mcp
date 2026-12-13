import { expect, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { StatusBar } from "./status-bar"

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
