import { expect, mock, spyOn, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { TerminalsScreen } from "./terminals-screen"

test("cycling the only machine preserves the active terminal output", async () => {
  const list = spyOn(api, "terminals").mockResolvedValue({
    machine: "local", sessions: [{ session_id: "term-1" }],
  })
  const read = spyOn(api, "terminalRead").mockResolvedValue({ session_id: "term-1", output: "Existing output" })
  const audit = spyOn(api, "audit").mockResolvedValue({ entries: [], count: 0, total_matched: 0 })
  const action = spyOn(api, "terminalAction").mockResolvedValue({})
  const onMachine = mock(() => {})
  const setup = await testRender(
    <TerminalsScreen machines={[{ name: "local", status: "online" }]} machine="local"
      onMachine={onMachine} width={110} height={30} keyboardEnabled
      onInteractionLockChange={() => {}} onRawModeChange={() => {}} setStatus={() => {}} />,
    { width: 110, height: 30, kittyKeyboard: true },
  )
  try {
    for (let attempt = 0; attempt < 50 && !setup.captureCharFrame().includes("Existing output"); attempt++) {
      await act(async () => {
        await new Promise(resolve => setTimeout(resolve, 10))
        await setup.renderOnce()
      })
    }
    expect(setup.captureCharFrame()).toContain("Existing output")
    for (const key of ["[", "]"]) {
      await act(async () => { setup.mockInput.pressKey(key, { meta: true }) })
      await act(async () => { await setup.renderOnce() })
      expect(setup.captureCharFrame()).toContain("Existing output")
    }
    expect(onMachine).not.toHaveBeenCalled()
  } finally {
    await act(async () => { setup.renderer.destroy() })
    action.mockRestore()
    audit.mockRestore()
    read.mockRestore()
    list.mockRestore()
  }
})
