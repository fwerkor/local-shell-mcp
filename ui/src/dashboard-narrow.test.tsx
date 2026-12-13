import { expect, test } from "bun:test"
import { useTerminalDimensions } from "@opentui/react"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { DashboardScreen } from "./dashboard-screen"
import type { DashboardPayload } from "./types"

test("the Dashboard summary stays inside narrow terminals after resizing", async () => {
  const original = api.dashboard
  const payload = {
    generated_at: 100, health: "healthy", version: {}, machines: { counts: { online: 1, total: 1 }, machines: [] },
    jobs: [{ name: "build", job_id: "1", status: "running" }], job_counts: { running: 1 },
    sessions: [], activity: [], alerts: [],
    system: { timestamp: 100, cpu_percent: 11, memory_percent: 22, disk_percent: 33 },
  } as unknown as DashboardPayload
  const snapshot = Promise.withResolvers<DashboardPayload>()
  api.dashboard = () => snapshot.promise
  const setStatus = () => {}
  function Dashboard() {
    const { width, height } = useTerminalDimensions()
    return <DashboardScreen width={width} height={height} keyboardEnabled setStatus={setStatus} />
  }
  const setup = await testRender(<Dashboard />, { width: 180, height: 38 })
  try {
    await act(async () => snapshot.resolve(payload))
    for (const [width, height] of [[80, 24], [45, 16], [36, 16], [59, 16], [60, 16], [80, 24]] as const) {
      await act(async () => setup.resize(width, height))
      await act(async () => { await setup.renderOnce() })
      await act(async () => { await setup.renderOnce() })
      const frame = setup.captureCharFrame()
      const summary = frame.split("\n").slice(0, 4)
      expect(summary[1]).toContain("● HEALTHY")
      if (width < 60) {
        expect(summary[2]).toContain("Nodes 1/1")
        expect(summary[2]).toContain("Jobs 1")
      }
      expect(summary[3]?.trimEnd().endsWith("╯")).toBe(true)
    }
  } finally {
    api.dashboard = original
    await act(async () => setup.renderer.destroy())
  }
})
