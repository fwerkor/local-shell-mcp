import { expect, spyOn, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { SessionsScreen } from "./sessions-screen"

test("manual refresh retries a failed detail request for an unchanged session", async () => {
  const session = {
    session_id: "s_test", status: "active", created_at: 1, updated_at: 1,
    progress: { findings: [], blockers: [] }, recent_activity: [],
  }
  const listing = spyOn(api, "sessions").mockResolvedValue({
    sessions: [session], counts: { active: 1, completed: 0, cancelled: 0, stale: 0, total: 1 },
  })
  const detail = spyOn(api, "sessionDetail")
    .mockRejectedValueOnce(new Error("temporarily unavailable"))
    .mockResolvedValue({ ...session, recent_activity: [
      { seq: 1, ts: 1, actor: "agent", type: "session.report", data: { summary: "Recovered activity" } },
    ] })
  const setup = await testRender(
    <SessionsScreen width={120} height={40} keyboardEnabled setStatus={() => {}}
      onInteractionLockChange={() => {}} />,
    { width: 120, height: 40 },
  )
  try {
    await act(async () => { await setup.renderOnce() })
    expect(detail).toHaveBeenCalledTimes(1)
    await act(async () => { setup.mockInput.pressKey("r") })
    await act(async () => { await setup.renderOnce() })
    expect(listing).toHaveBeenCalledTimes(2)
    expect(setup.captureCharFrame()).toContain("Recovered activity")
  } finally {
    await act(async () => { setup.renderer.destroy() })
    detail.mockRestore()
    listing.mockRestore()
  }
})
