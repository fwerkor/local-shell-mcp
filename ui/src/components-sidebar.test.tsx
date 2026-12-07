import { describe, expect, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { MachineSidebar } from "./components"

describe("MachineSidebar", () => {
  test("shows the shortcut that the current screen actually binds", async () => {
    const files = await testRender(
      <MachineSidebar machines={[{ name: "local", status: "online" }]} selected="local" />,
      { width: 30, height: 8 },
    )
    await act(async () => {
      await files.renderOnce()
    })
    const filesFrame = files.captureCharFrame()
    files.renderer.destroy()
    expect(filesFrame).toContain("[ / ] machine")

    const terminals = await testRender(
      <MachineSidebar
        machines={[{ name: "local", status: "online" }]}
        selected="local"
        shortcutHint="  Alt+[ / ]"
      />,
      { width: 30, height: 8 },
    )
    await act(async () => {
      await terminals.renderOnce()
    })
    const terminalsFrame = terminals.captureCharFrame()
    terminals.renderer.destroy()
    expect(terminalsFrame).toContain("Alt+[ / ]")
    expect(terminalsFrame).not.toContain("[ / ] machine")
  })
})
