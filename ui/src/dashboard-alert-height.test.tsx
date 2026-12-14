import { expect, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { DashboardScreen } from "./dashboard-screen"
import type { DashboardPayload } from "./types"

test("short dashboards leave room for the count of hidden alerts", async () => {
  const original = api.dashboard
  const alerts = Array.from({ length: 12 }, (_, i) => ({
    severity: "warning", title: `Issue-${i}`, detail: `Detail-${i}`,
  }))
  api.dashboard = async () => ({
    health: "attention", version: {}, machines: { counts: {}, machines: [] },
    jobs: [], job_counts: {}, sessions: [], activity: [], alerts, system: { timestamp: 1 },
  } as unknown as DashboardPayload)
  try {
    for (const [width, height, expected] of [[78, 24, 4], [100, 24, 1], [120, 30, 3], [180, 38, 5]] as const) {
      const setup = await testRender(
        <DashboardScreen width={width} height={height} keyboardEnabled setStatus={() => {}} />,
        { width, height },
      )
      try {
        await act(async () => { await setup.renderOnce() })
        await act(async () => { await setup.renderOnce() })
        const frame = setup.captureCharFrame()
        const shown = frame.match(/Issue-\d+/g)?.length ?? 0
        expect(shown).toBe(expected)
        expect(frame.match(/Detail-\d+/g) ?? []).toHaveLength(width === 78 ? 0 : shown)
        expect(frame).toContain(`+${alerts.length - shown} more alerts`)
      } finally {
        await act(async () => setup.renderer.destroy())
      }
    }
  } finally {
    api.dashboard = original
  }
})
