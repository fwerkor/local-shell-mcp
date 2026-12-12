import { expect, spyOn, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { TerminalsScreen } from "./terminals-screen"

test("typing immediately after Enter keeps the next command", async () => {
  const list = spyOn(api, "terminals").mockResolvedValue({
    machine: "local", sessions: [{ session_id: "term-1" }],
  })
  const read = spyOn(api, "terminalRead").mockResolvedValue({ session_id: "term-1", output: "Ready" })
  const audit = spyOn(api, "audit").mockResolvedValue({ entries: [], count: 0, total_matched: 0 })
  const action = spyOn(api, "terminalAction").mockResolvedValue({})
  const setup = await testRender(
    <TerminalsScreen machines={[{ name: "local", status: "online" }]} machine="local"
      onMachine={() => {}} width={110} height={30} keyboardEnabled
      onInteractionLockChange={() => {}} onRawModeChange={() => {}} setStatus={() => {}} />,
    { width: 110, height: 30 },
  )
  try {
    await act(async () => { await setup.renderOnce() })
    await act(async () => {
      setup.mockInput.pressKey("a")
      setup.mockInput.pressEnter()
      setup.mockInput.pressKey("b")
      await new Promise(resolve => setTimeout(resolve, 10))
      setup.mockInput.pressEnter()
      await new Promise(resolve => setTimeout(resolve, 100))
    })
    const commands = action.mock.calls.filter(([operation]) => operation === "send")
      .map(([, body]) => body.input_text)
    expect(commands).toEqual(["a", "b"])
  } finally {
    await act(async () => { setup.renderer.destroy() })
    action.mockRestore()
    audit.mockRestore()
    read.mockRestore()
    list.mockRestore()
  }
})
