import { expect, spyOn, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { TerminalsScreen } from "./terminals-screen"

test("returning to a terminal recalls the latest command from its fresh input", async () => {
  const list = spyOn(api, "terminals").mockResolvedValue({
    machine: "local", sessions: [{ session_id: "first" }, { session_id: "second" }],
  })
  const read = spyOn(api, "terminalRead").mockImplementation(async (_machine, id) => ({
    session_id: id, output: id + " output",
  }))
  const audit = spyOn(api, "audit").mockResolvedValue({ entries: [], count: 0, total_matched: 0 })
  const action = spyOn(api, "terminalAction").mockResolvedValue({})
  const setup = await testRender(
    <TerminalsScreen machines={[{ name: "local", status: "online" }]} machine="local"
      onMachine={() => {}} width={110} height={30} keyboardEnabled
      onInteractionLockChange={() => {}} onRawModeChange={() => {}} setStatus={() => {}} />,
    { width: 110, height: 30, kittyKeyboard: true },
  )
  async function waitForOutput(id: string) {
    for (let i = 0; i < 40 && !setup.captureCharFrame().includes(id + " output"); i++) {
      await act(async () => {
        await new Promise(resolve => setTimeout(resolve, 10))
        await setup.renderOnce()
      })
    }
    expect(setup.captureCharFrame()).toContain(id + " output")
  }
  try {
    await waitForOutput("first")
    for (const key of ["a", "b"]) {
      await act(async () => {
        setup.mockInput.pressKey(key)
        setup.mockInput.pressEnter()
        await new Promise(resolve => setTimeout(resolve, 100))
      })
    }
    await act(async () => { setup.mockInput.pressArrow("up") })
    await act(async () => { setup.mockInput.pressArrow("right", { meta: true }) })
    await waitForOutput("second")
    await act(async () => { setup.mockInput.pressArrow("left", { meta: true }) })
    await waitForOutput("first")
    await act(async () => {
      setup.mockInput.pressArrow("up")
      setup.mockInput.pressEnter()
      await new Promise(resolve => setTimeout(resolve, 100))
    })
    expect(action.mock.calls.filter(([op]) => op === "send").map(([, args]) => args.input_text))
      .toEqual(["a", "b", "b"])
  } finally {
    await act(async () => { setup.renderer.destroy() })
    action.mockRestore()
    audit.mockRestore()
    read.mockRestore()
    list.mockRestore()
  }
})
