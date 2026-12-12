import { expect, spyOn, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { TerminalsScreen } from "./terminals-screen"

test("starting a terminal preserves repeated spaces inside the workdir", async () => {
  const list = spyOn(api, "terminals").mockResolvedValue({ machine: "local", sessions: [] })
  const start = spyOn(api, "terminalAction").mockResolvedValue({ session_id: "build" })
  const setup = await testRender(
    <TerminalsScreen machines={[{ name: "local", status: "online" }]} machine="local"
      onMachine={() => {}} width={110} height={30} keyboardEnabled
      onInteractionLockChange={() => {}} onRawModeChange={() => {}} setStatus={() => {}} />,
    { width: 110, height: 30, kittyKeyboard: true },
  )
  try {
    await act(async () => { await setup.renderOnce() })
    await act(async () => { setup.mockInput.pressKey("n", { meta: true }) })
    await act(async () => { await setup.mockInput.typeText("build   /work/My  Project") })
    await act(async () => { setup.mockInput.pressEnter() })
    expect(start).toHaveBeenCalledWith("start", { machine: "local", name: "build", cwd: "/work/My  Project" })
  } finally {
    await act(async () => { setup.renderer.destroy() })
    start.mockRestore()
    list.mockRestore()
  }
})
