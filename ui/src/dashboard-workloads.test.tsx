import { expect, test } from "bun:test"
import { useTerminalDimensions } from "@opentui/react"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { DashboardScreen } from "./dashboard-screen"
import type { DashboardPayload } from "./types"

test("active jobs and standalone sessions stay inside the workload panel", async () => {
  const original = api.dashboard
  const payload = {
    generated_at: 100, health: "healthy", version: {}, machines: { counts: {}, machines: [] },
    jobs: Array.from({ length: 12 }, (_, i) => ({ job_id: `job-${i}`, status: "running" })),
    job_counts: { running: 12 }, sessions: [{ session_id: "shell-A" }, { session_id: "shell-B" }],
    activity: [], alerts: [],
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
    for (const [width, height] of [[180, 38], [78, 24], [100, 24], [120, 30], [180, 38]] as const) {
      await act(async () => setup.resize(width, height))
      await act(async () => { await setup.renderOnce() })
      await act(async () => { await setup.renderOnce() })
      const frame = setup.captureCharFrame()
      const lines = frame.split("\n")
      const start = lines.findIndex(line => line.includes("Active workloads"))
      const end = lines.findIndex((line, i) => i > start && line.startsWith("╰"))
      const panel = lines.slice(start + 1, end).map(line => line.split("│")[3]).join("\n")
      const visible = frame.match(/job-\d+/g) ?? []
      expect(visible).toHaveLength(width === 180 ? 7 : 2)
      expect(panel.match(/job-\d+/g) ?? []).toEqual(visible)
      expect(panel).toContain("shell-A")
      expect(panel).toContain("shell-B")
    }
  } finally {
    api.dashboard = original
    await act(async () => setup.renderer.destroy())
  }
})
