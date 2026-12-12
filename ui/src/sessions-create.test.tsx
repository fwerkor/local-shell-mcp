import { expect, spyOn, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { SessionsScreen } from "./sessions-screen"
import type { LogicalSession, LogicalSessionsPayload } from "./types"

test("a delayed list refresh selects the newly created session", async () => {
  const previous: LogicalSession = {
    session_id: "s_previous", status: "active", created_at: 1, updated_at: 1,
    progress: { summary: "Previous progress", findings: [], blockers: [] }, recent_activity: [],
  }
  const created = { ...previous, session_id: "s_created",
    progress: { ...previous.progress, summary: "New session progress" } }
  const counts = { active: 1, total: 1, cancelled: 0, completed: 0, stale: 0 }
  let resolveList!: (value: LogicalSessionsPayload) => void
  const pending = new Promise<LogicalSessionsPayload>(resolve => { resolveList = resolve })
  const list = spyOn(api, "sessions").mockResolvedValueOnce({ sessions: [previous], counts })
    .mockReturnValueOnce(pending)
  const detail = spyOn(api, "sessionDetail").mockImplementation(async id =>
    id === created.session_id ? created : previous)
  const start = spyOn(api, "sessionAction").mockResolvedValue(created)
  const setup = await testRender(
    <SessionsScreen width={120} height={40} keyboardEnabled setStatus={() => {}}
      onInteractionLockChange={() => {}} />,
    { width: 120, height: 40, kittyKeyboard: true },
  )
  try {
    await act(async () => { await setup.renderOnce() })
    await act(async () => { setup.mockInput.pressKey("n") })
    await act(async () => { setup.mockInput.pressEnter({ ctrl: true }) })
    expect(start).toHaveBeenCalledTimes(1)
    expect(list).toHaveBeenCalledTimes(2)
    await act(async () => {
      resolveList({ sessions: [created, previous], counts: { ...counts, active: 2, total: 2 } })
    })
    await act(async () => { await setup.renderOnce() })
    expect(setup.captureCharFrame()).toContain("New session progress")
  } finally {
    await act(async () => { setup.renderer.destroy() })
    start.mockRestore()
    detail.mockRestore()
    list.mockRestore()
  }
})
