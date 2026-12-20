import { expect, spyOn, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { TerminalsScreen } from "./terminals-screen"

test("terminal audit rail can scroll to records beyond the first screen", async () => {
  const entries = Array.from({ length: 45 }, (_, index) => ({
    ts: index + 1,
    event: `call-${String(index + 1).padStart(2, "0")}`,
    node: "local",
    operation: "read",
  }))
  const list = spyOn(api, "terminals").mockResolvedValue({
    machine: "local", sessions: [{ session_id: "term-1" }],
  })
  const read = spyOn(api, "terminalRead").mockResolvedValue({ session_id: "term-1", output: "Live output" })
  const audit = spyOn(api, "audit").mockResolvedValue({
    entries, count: entries.length, total_matched: entries.length,
  })
  const resize = spyOn(api, "terminalAction").mockResolvedValue({})
  const setup = await testRender(
    <TerminalsScreen machines={[{ name: "local", status: "online" }]} machine="local"
      onMachine={() => {}} width={140} height={35} keyboardEnabled
      onInteractionLockChange={() => {}} onRawModeChange={() => {}} setStatus={() => {}} />,
    { width: 140, height: 35 },
  )
  try {
    for (let attempt = 0; attempt < 30 && !setup.captureCharFrame().includes("call-01"); attempt++) {
      await act(async () => {
        await new Promise(resolve => setTimeout(resolve, 10))
        await setup.renderOnce()
      })
    }
    expect(setup.captureCharFrame()).toContain("call-01")
    expect(setup.captureCharFrame()).not.toContain("call-45")
    const lines = setup.captureCharFrame().split("\n")
    const y = lines.findIndex((line) => line.includes("call-01"))
    const x = lines[y]?.indexOf("call-01") ?? -1
    expect(y).toBeGreaterThanOrEqual(0)
    expect(x).toBeGreaterThanOrEqual(0)
    for (let step = 0; step < 200 && !setup.captureCharFrame().includes("call-45"); step++) {
      await act(async () => { await setup.mockMouse.scroll(x, y, "down") })
      await act(async () => { await setup.renderOnce() })
    }
    expect(setup.captureCharFrame()).toContain("call-45")
  } finally {
    await act(async () => { setup.renderer.destroy() })
    resize.mockRestore()
    audit.mockRestore()
    read.mockRestore()
    list.mockRestore()
  }
})
