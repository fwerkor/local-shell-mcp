import { expect, spyOn, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { SessionsScreen } from "./sessions-screen"
import type { LogicalSession } from "./types"

test("refresh updates the details of a session that stays selected", async () => {
  let session: LogicalSession = {
    session_id: "s_test", status: "active", created_at: 1, updated_at: 1,
    progress: { summary: "Initial progress", blockers: [], findings: [] },
    recent_activity: [],
  }
  const list = spyOn(api, "sessions").mockImplementation(async () => ({
    sessions: [{ ...session, recent_activity: [] }],
    counts: { active: 1, completed: 0, cancelled: 0, stale: 0, total: 1 },
  }))
  const detail = spyOn(api, "sessionDetail").mockImplementation(async () => session)
  const setup = await testRender(
    <SessionsScreen width={120} height={40} keyboardEnabled
      setStatus={() => {}} onInteractionLockChange={() => {}} />,
    { width: 120, height: 40 },
  )
  try {
    await act(async () => { await setup.renderOnce() })
    expect(setup.captureCharFrame()).toContain("Initial progress")
    session = { ...session, updated_at: 2,
      progress: { ...session.progress, summary: "Updated progress" },
      recent_activity: [{ seq: 1, ts: 2, actor: "agent", type: "session.report",
        data: { summary: "Activity from detail" } }],
    }
    await act(async () => { setup.mockInput.pressKey("r") })
    await act(async () => { await setup.renderOnce() })
    expect(setup.captureCharFrame()).toContain("Updated progress")
    expect(setup.captureCharFrame()).toContain("Activity from detail")
  } finally {
    await act(async () => { setup.renderer.destroy() })
    detail.mockRestore()
    list.mockRestore()
  }
})

test("background refresh keeps the loaded session list visible", async () => {
  const session: LogicalSession = {
    session_id: "s_stable", status: "active", created_at: 1, updated_at: 1,
    label: "Stable session",
    progress: { summary: "Still here", blockers: [], findings: [] },
    recent_activity: [],
  }
  let calls = 0
  const releases: Array<() => void> = []
  const list = spyOn(api, "sessions").mockImplementation(async () => {
    calls += 1
    if (calls > 1) {
      await new Promise<void>((resolve) => {
        releases.push(resolve)
      })
    }
    return {
      sessions: [session],
      counts: { active: 1, completed: 0, cancelled: 0, stale: 0, total: 1 },
    }
  })
  const detail = spyOn(api, "sessionDetail").mockImplementation(async () => session)
  const setup = await testRender(
    <SessionsScreen width={120} height={40} keyboardEnabled
      setStatus={() => {}} onInteractionLockChange={() => {}} />,
    { width: 120, height: 40 },
  )
  try {
    await act(async () => { await setup.renderOnce() })
    expect(setup.captureCharFrame()).toContain("Stable session")
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 4200))
    })
    await act(async () => { await setup.renderOnce() })
    const frame = setup.captureCharFrame()
    expect(frame).toContain("Stable session")
    expect(frame).not.toContain("Loading logical sessions")
    const lines = frame.split("\n")
    const y = lines.findIndex((line) => line.includes("refresh"))
    const x = lines[y]?.indexOf("refresh") ?? -1
    expect(y).toBeGreaterThanOrEqual(0)
    expect(x).toBeGreaterThanOrEqual(0)
    await act(async () => { await setup.mockMouse.click(x, y) })
    await act(async () => { await setup.renderOnce() })
    expect(calls).toBeGreaterThan(2)
    for (const release of releases) release()
  } finally {
    await act(async () => { setup.renderer.destroy() })
    detail.mockRestore()
    list.mockRestore()
  }
})
