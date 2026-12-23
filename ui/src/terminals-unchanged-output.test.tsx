import { expect, spyOn, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { TerminalsScreen } from "./terminals-screen"

test("terminal poll keeps the same output and still shows later changes", async () => {
  const list = spyOn(api, "terminals").mockResolvedValue({
    machine: "local", sessions: [{ session_id: "term-1" }],
  })
  let output = "Ready"
  const read = spyOn(api, "terminalRead").mockImplementation(async () => ({
    session_id: "term-1",
    output,
  }))
  const audit = spyOn(api, "audit").mockResolvedValue({ entries: [], count: 0, total_matched: 0 })
  const resize = spyOn(api, "terminalAction").mockResolvedValue({})
  const setup = await testRender(
    <TerminalsScreen machines={[{ name: "local", status: "online" }]} machine="local"
      onMachine={() => {}} width={110} height={30} keyboardEnabled
      onInteractionLockChange={() => {}} onRawModeChange={() => {}} setStatus={() => {}} />,
    { width: 110, height: 30 },
  )
  try {
    for (let attempt = 0; attempt < 30 && !setup.captureCharFrame().includes("Ready"); attempt++) {
      await act(async () => {
        await new Promise(resolve => setTimeout(resolve, 10))
        await setup.renderOnce()
      })
    }
    expect(setup.captureCharFrame()).toContain("Ready")
    const readsAfterLoad = read.mock.calls.length
    for (let attempt = 0; attempt < 40 && read.mock.calls.length <= readsAfterLoad; attempt++) {
      await act(async () => {
        await new Promise(resolve => setTimeout(resolve, 50))
        await setup.renderOnce()
      })
    }
    expect(read.mock.calls.length).toBeGreaterThan(readsAfterLoad)
    expect(setup.captureCharFrame()).toContain("Ready")

    output = "Updated"
    for (let attempt = 0; attempt < 40 && !setup.captureCharFrame().includes("Updated"); attempt++) {
      await act(async () => {
        await new Promise(resolve => setTimeout(resolve, 50))
        await setup.renderOnce()
      })
    }
    expect(setup.captureCharFrame()).toContain("Updated")
  } finally {
    await act(async () => { setup.renderer.destroy() })
    resize.mockRestore()
    audit.mockRestore()
    read.mockRestore()
    list.mockRestore()
  }
})
