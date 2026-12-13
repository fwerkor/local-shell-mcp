import { expect, spyOn, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { FilesScreen } from "./files-screen"

test.each(["refresh", "hidden"])("%s keeps the selected file when earlier rows appear", async (action) => {
  let names = [".config", "a", "b", "c"]
  const initial = Promise.withResolvers<void>()
  const listing = spyOn(api, "files").mockImplementation(async (machine, path) => {
    await initial.promise
    return {
      machine, path, parent: ".", parent_entries: [],
      entries: names.map(name => ({ name, path: name, type: "file" as const, hidden: name.startsWith(".") })),
    }
  })
  const preview = spyOn(api, "filePreview").mockResolvedValue({ kind: "text", content: "" })
  const setup = await testRender(
    <FilesScreen machines={[{ name: "local", status: "online" }]} machine="local"
      width={120} height={30} keyboardEnabled onMachine={() => {}}
      setStatus={() => {}} onInteractionLockChange={() => {}} />,
    { width: 120, height: 30 },
  )
  try {
    await act(async () => initial.resolve())
    await act(async () => { await setup.renderOnce() })
    await act(async () => setup.mockInput.pressKey("j"))
    await act(async () => { await setup.renderOnce() })
    expect(setup.captureCharFrame()).toContain("Selected · b")
    if (action === "refresh") {
      names = ["a", "aa", "b", "c"]
      await act(async () => setup.mockInput.pressKey("r", { shift: true }))
    } else {
      await act(async () => setup.mockInput.pressKey("."))
    }
    await act(async () => { await setup.renderOnce() })
    expect(setup.captureCharFrame()).toContain("Selected · b")
    await act(async () => setup.mockInput.pressKey("y"))
    await act(async () => { await setup.renderOnce() })
    expect(setup.captureCharFrame()).toContain("copy: local:b")

    names = ["a"]
    await act(async () => setup.mockInput.pressKey("r", { shift: true }))
    await act(async () => { await setup.renderOnce() })
    expect(setup.captureCharFrame()).toContain("Selected · a")
  } finally {
    await act(async () => { setup.renderer.destroy() })
    preview.mockRestore()
    listing.mockRestore()
  }
})
