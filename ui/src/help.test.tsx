import { expect, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { Help } from "./help"

test("keyboard guide scrolls to shortcuts that do not fit on a short terminal", async () => {
  const setup = await testRender(<Help close={() => {}} />, { width: 90, height: 16 })
  try {
    await act(async () => { await setup.renderOnce() })
    const initial = setup.captureCharFrame()
    expect(initial).toContain("Keyboard guide")
    expect(initial).toContain("Global navigation")
    expect(initial).not.toContain("Audit policy")
    for (let step = 0; step < 20 && !setup.captureCharFrame().includes("Audit policy"); step++) {
      await act(async () => { setup.mockInput.pressKey("j") })
      await act(async () => { await setup.renderOnce() })
    }
    expect(setup.captureCharFrame()).toContain("Audit policy")
    expect(setup.captureCharFrame()).toContain("Files: h parent")
  } finally {
    await act(async () => { setup.renderer.destroy() })
  }
})
