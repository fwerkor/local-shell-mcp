import { expect, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { BOOTSTRAP_IDLE_MS, BOOTSTRAP_RETRY_MS, useTuiBootstrap } from "./use-tui-bootstrap"
import type { BootstrapPayload } from "./types"

async function scheduledDelays(bootstrap: typeof api.bootstrap): Promise<number[]> {
  const originalBootstrap = api.bootstrap
  const originalSetTimeout = globalThis.setTimeout
  const delays: number[] = []
  api.bootstrap = bootstrap
  globalThis.setTimeout = ((handler: TimerHandler, delay?: number, ...args: unknown[]) => {
    delays.push(Number(delay))
    return originalSetTimeout(handler, delay, ...args)
  }) as typeof setTimeout

  function Harness() {
    const { status } = useTuiBootstrap()
    return <text content={status} />
  }

  const setup = await testRender(<Harness />, { width: 80, height: 4 })
  try {
    await act(async () => {
      await setup.renderOnce()
      await Promise.resolve()
      await new Promise((resolve) => originalSetTimeout(resolve, 20))
    })
    return delays
  } finally {
    api.bootstrap = originalBootstrap
    globalThis.setTimeout = originalSetTimeout
    await act(async () => setup.renderer.destroy())
  }
}

test("bootstrap slows polling after a successful machine list load", async () => {
  const machines = { counts: { online: 1, total: 1 }, machines: [{ name: "local", status: "online" }] }
  const delays = await scheduledDelays(async () => (
    { machines, version: {}, features: { remote: false, wallpaper: "none" } } as BootstrapPayload
  ))
  expect(delays).toContain(BOOTSTRAP_IDLE_MS)
  expect(delays).not.toContain(BOOTSTRAP_RETRY_MS)
})

test("bootstrap keeps the faster retry interval while the machine list is unavailable", async () => {
  const delays = await scheduledDelays(async () => {
    throw new Error("machine list unavailable")
  })
  expect(delays).toContain(BOOTSTRAP_RETRY_MS)
  expect(delays).not.toContain(BOOTSTRAP_IDLE_MS)
})
