import { expect, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { DashboardScreen } from "./dashboard-screen"
import { useTuiBootstrap } from "./use-tui-bootstrap"
import type { BootstrapPayload, DashboardPayload } from "./types"

test("machine refresh preserves a Dashboard error until the page recovers", async () => {
  const original = { bootstrap: api.bootstrap, dashboard: api.dashboard }
  const bootstrap = Promise.withResolvers<BootstrapPayload>()
  const dashboard = Promise.withResolvers<DashboardPayload>()
  api.bootstrap = () => bootstrap.promise
  api.dashboard = () => dashboard.promise
  const machines = { counts: { online: 1, total: 1 }, machines: [{ name: "local", status: "online" }] }
  let reload: () => Promise<void>
  function Harness() {
    const { bootstrap, loadBootstrap, status, setStatus } = useTuiBootstrap()
    reload = loadBootstrap
    return (
      <box style={{ height: "100%" }}>
        <DashboardScreen width={120} height={34} keyboardEnabled setStatus={setStatus} />
        <text content={`${bootstrap?.machines.counts.online} online · ${status}`} />
      </box>
    )
  }
  const setup = await testRender(<Harness />, { width: 120, height: 36 })
  const frame = async () => {
    await act(async () => { await setup.renderOnce() })
    return setup.captureCharFrame()
  }
  try {
    await act(async () => dashboard.reject(new Error("snapshot unavailable")))
    expect(await frame()).toContain("Dashboard: snapshot unavailable")
    await act(async () => bootstrap.resolve({ machines, version: {}, features: { remote: false, wallpaper: "none" } } as BootstrapPayload))
    const loaded = await frame()
    expect(loaded).toContain("1 online")
    expect(loaded).toContain("Dashboard: snapshot unavailable")

    api.bootstrap = async () => { throw new Error("machine list unavailable") }
    await act(async () => reload())
    expect(await frame()).toContain("Connection failed: machine list unavailable")
    api.bootstrap = () => bootstrap.promise
    await act(async () => reload())
    expect(await frame()).toContain("Dashboard: snapshot unavailable")

    api.dashboard = async () => ({
      health: "healthy", version: {}, machines, jobs: [], job_counts: {}, sessions: [],
      activity: [], alerts: [], system: { timestamp: 1 },
    } as unknown as DashboardPayload)
    await act(async () => setup.mockInput.pressKey("r"))
    expect(await frame()).toContain("Dashboard ready")
  } finally {
    Object.assign(api, original)
    await act(async () => setup.renderer.destroy())
  }
})
