import { expect, spyOn, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { FilesScreen } from "./files-screen"

test.each([["y", "copy"], ["x", "move"]])("%s keeps the listed filename when pasting", async (key, action) => {
  const name = "part\\notes.txt"
  const listing = spyOn(api, "files").mockImplementation(async (machine, path) => ({
    machine, path, parent: ".", parent_entries: [],
    entries: path === "." ? [
      { name: "dest", path: "dest", type: "dir" },
      { name, path: name, type: "file" },
    ] : [],
  }))
  const preview = spyOn(api, "filePreview").mockResolvedValue({ kind: "directory", entries: [] })
  const mutate = spyOn(api, "fileAction").mockResolvedValue({})
  const setup = await testRender(
    <FilesScreen machines={[{ name: "local", status: "online" }]} machine="local"
      width={120} height={30} keyboardEnabled onMachine={() => {}}
      setStatus={() => {}} onInteractionLockChange={() => {}} />,
    { width: 120, height: 30 },
  )
  try {
    await act(async () => { await setup.renderOnce() })
    for (const input of ["j", key, "k", "l", "p"]) {
      await act(async () => { setup.mockInput.pressKey(input) })
    }
    expect(mutate).toHaveBeenCalledWith(action, { machine: "local", path: name, destination: `dest/${name}` })
  } finally {
    await act(async () => { setup.renderer.destroy() })
    mutate.mockRestore()
    preview.mockRestore()
    listing.mockRestore()
  }
})
