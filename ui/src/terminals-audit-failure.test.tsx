import { expect, spyOn, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { TerminalsScreen } from "./terminals-screen"

test.each(["audit", "terminal"])("a failed %s read leaves the other terminal pane available", async failed => {
  const list = spyOn(api, "terminals").mockResolvedValue({
    machine: "local", sessions: [{ session_id: "term-1" }],
  })
  const read = spyOn(api, "terminalRead").mockResolvedValue({ session_id: "term-1", output: "Live output" })
  const audit = spyOn(api, "audit").mockResolvedValue({
    entries: [{ ts: 1, event: "Audit record", node: "local", operation: "read" }],
    count: 1, total_matched: 1,
  })
  if (failed === "audit") audit.mockRejectedValue(new Error("Audit read failed"))
  else read.mockRejectedValue(new Error("Terminal read failed"))
  const resize = spyOn(api, "terminalAction").mockResolvedValue({})
  const setup = await testRender(
    <TerminalsScreen machines={[{ name: "local", status: "online" }]} machine="local"
      onMachine={() => {}} width={140} height={35} keyboardEnabled
      onInteractionLockChange={() => {}} onRawModeChange={() => {}} setStatus={() => {}} />,
    { width: 140, height: 35 },
  )
  try {
    const expected = failed === "audit" ? "Live output" : "Audit record"
    for (let attempt = 0; attempt < 30 && !setup.captureCharFrame().includes(expected); attempt++) {
      await act(async () => {
        await new Promise(resolve => setTimeout(resolve, 10))
        await setup.renderOnce()
      })
    }
    expect(setup.captureCharFrame()).toContain(expected)
    expect(setup.captureCharFrame()).toContain(failed === "audit" ? "Audit unavailable" : "Terminal output unavailable")
  } finally {
    await act(async () => { setup.renderer.destroy() })
    resize.mockRestore()
    audit.mockRestore()
    read.mockRestore()
    list.mockRestore()
  }
})
