import { expect, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { DashboardScreen } from "./dashboard-screen"
import type { DashboardPayload } from "./types"

test("background refresh keeps the dashboard refresh control ready", async () => {
  const original = api.dashboard
  const payload = {
    generated_at: 100, health: "healthy", version: {},
    machines: { counts: { online: 1, total: 1 }, machines: [{ name: "node-0", status: "online", workdir: "/workspace" }] },
    jobs: [], job_counts: {}, sessions: [], activity: [], alerts: [],
    system: { timestamp: 100, cpu_percent: 11, memory_percent: 22, disk_percent: 33 },
  } as unknown as DashboardPayload
  let calls = 0
  const releases: Array<() => void> = []
  api.dashboard = async () => {
    calls += 1
    if (calls > 1) {
      await new Promise<void>((resolve) => {
        releases.push(resolve)
      })
    }
    return payload
  }
  const setup = await testRender(
    <DashboardScreen width={120} height={34} keyboardEnabled setStatus={() => {}} />,
    { width: 120, height: 34 },
  )
  try {
    await act(async () => { await setup.renderOnce() })
    expect(setup.captureCharFrame()).toContain("refresh")
    expect(setup.captureCharFrame()).not.toContain("refreshing")
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 3200))
    })
    await act(async () => { await setup.renderOnce() })
    const frame = setup.captureCharFrame()
    expect(frame).toContain("refresh")
    expect(frame).not.toContain("refreshing")
    for (const release of releases) release()
  } finally {
    api.dashboard = original
    await act(async () => setup.renderer.destroy())
  }
})
