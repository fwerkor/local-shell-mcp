import { expect, spyOn, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { FilesScreen } from "./files-screen"

test.each([
  { key: "y", action: "copy", directory: "dest\\", windows: false, target: "dest\\/" },
  { key: "x", action: "move", directory: "dest\\", windows: false, target: "dest\\/" },
  { key: "y", action: "copy", directory: "C:\\", windows: true, target: "C:/" },
])("paste on windows=$windows uses the listed directory and filename for $action", async ({ key, action, directory, windows, target }) => {
  const name = windows ? "notes.txt" : "part\\notes.txt"
  const listing = spyOn(api, "files").mockImplementation(async (machine, path) => ({
    machine, path, windows_paths: windows, parent: ".", parent_entries: [],
    entries: path === "." ? [
      { name: directory, path: directory, type: "dir" },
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
    expect(mutate).toHaveBeenCalledWith(action, { machine: "local", path: name, destination: `${target}${name}` })
  } finally {
    await act(async () => { setup.renderer.destroy() })
    mutate.mockRestore()
    preview.mockRestore()
    listing.mockRestore()
  }
})
