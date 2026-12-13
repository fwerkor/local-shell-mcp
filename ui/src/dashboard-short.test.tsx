import { expect, test } from "bun:test"
import { useTerminalDimensions } from "@opentui/react"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { DashboardScreen } from "./dashboard-screen"
import type { DashboardPayload } from "./types"

test("short dashboards keep the workload label above the border and refresh hint", async () => {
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
    for (const [width, height] of [[100, 24], [60, 14], [100, 12], [60, 8], [78, 16], [100, 24]] as const) {
      await act(async () => setup.resize(width, height))
      await act(async () => { await setup.renderOnce() })
      await act(async () => { await setup.renderOnce() })
      const frame = setup.captureCharFrame()
      expect(frame).toContain("r refresh")
      if (height < 24) {
        const row = frame.split("\n").find(line => line.includes("build"))
        if (height < 11) expect(row?.trim()).toContain("● build")
        else expect(row?.trim()).toMatch(/^│.*● build.*│$/)
        expect(frame).toContain("CPU 11%")
        expect(frame).toContain("HEALTHY")
      }
    }
    const refresh = Promise.withResolvers<DashboardPayload>()
    api.dashboard = () => refresh.promise
    await act(async () => setup.mockInput.pressKey("r"))
    await act(async () => { await setup.renderOnce() })
    expect(setup.captureCharFrame()).toContain("r refreshing")
    await act(async () => refresh.resolve(payload))
    await act(async () => { await setup.renderOnce() })
    expect(setup.captureCharFrame()).toContain("r refresh ")
  } finally {
    api.dashboard = original
    await act(async () => setup.renderer.destroy())
  }
})
