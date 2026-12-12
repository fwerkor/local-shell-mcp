import { expect, spyOn, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { FilesScreen } from "./files-screen"
import type { FilePreview } from "./types"

test("a delayed read cannot replace a more recently opened editor", async () => {
  const listing = spyOn(api, "files").mockResolvedValue({
    machine: "local", path: ".", parent: ".", parent_entries: [],
    entries: ["a", "b"].map(name => ({ name, path: name, type: "file" })),
  })
  const preview = spyOn(api, "filePreview").mockResolvedValue({ kind: "text" })
  let finishFirst!: (value: FilePreview) => void
  const first = new Promise<FilePreview>(resolve => { finishFirst = resolve })
  const read = spyOn(api, "fileContent")
    .mockReturnValueOnce(first)
    .mockResolvedValueOnce({ kind: "text", sha256: "b", content: "second file" })
  const setup = await testRender(
    <FilesScreen machines={[{ name: "local", status: "online" }]} machine="local"
      width={120} height={30} keyboardEnabled onMachine={() => {}}
      setStatus={() => {}} onInteractionLockChange={() => {}} />,
    { width: 120, height: 30 },
  )
  try {
    await act(async () => { await setup.renderOnce() })
    for (const key of ["e", "j", "e"]) {
      await act(async () => { setup.mockInput.pressKey(key) })
    }
    await act(async () => { await setup.renderOnce() })
    expect(setup.captureCharFrame()).toContain("Edit · b")
    await act(async () => { finishFirst({ kind: "text", sha256: "a", content: "first file" }) })
    await act(async () => { await setup.renderOnce() })
    expect(setup.captureCharFrame()).toContain("Edit · b")
  } finally {
    await act(async () => { setup.renderer.destroy() })
    read.mockRestore()
    preview.mockRestore()
    listing.mockRestore()
  }
})
