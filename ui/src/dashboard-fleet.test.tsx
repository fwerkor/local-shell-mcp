import { expect, test } from "bun:test"
import { useTerminalDimensions } from "@opentui/react"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { DashboardScreen } from "./dashboard-screen"
import type { DashboardPayload } from "./types"

test("node fleet keeps the hidden count and resource readings inside the panel", async () => {
  const original = api.dashboard
  const machines = Array.from({ length: 15 }, (_, i) => ({
    name: `node-${i}`, status: "online", workdir: "/workspace",
  }))
  const payload = {
    generated_at: 100, health: "healthy", version: {}, machines: { counts: { online: 15, total: 15 }, machines },
    jobs: [], job_counts: {}, sessions: [], activity: [], alerts: [],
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
      const start = lines.findIndex(line => line.includes("Node fleet"))
      const end = lines.findIndex((line, i) => i > start && line.startsWith("╰"))
      const panel = lines.slice(start + 1, end).map(line => line.split("│")[1]).join("\n")
      const visible = frame.match(/node-\d+/g) ?? []
      expect(visible.length).toBeGreaterThan(0)
      expect(panel.match(/node-\d+/g) ?? []).toEqual(visible)
      expect(panel).toContain(`+${machines.length - visible.length} more nodes`)
      for (const value of ["11%", "22%", "33%"]) expect(panel).toContain(value)
    }
  } finally {
    api.dashboard = original
    await act(async () => setup.renderer.destroy())
  }
})
