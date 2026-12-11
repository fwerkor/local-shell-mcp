import { expect, mock, spyOn, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { FilesScreen } from "./files-screen"

test("cycling a single machine keeps the directory and clipboard", async () => {
  const entry = { name: "notes.txt", path: "notes.txt", type: "file" }
  const listing = spyOn(api, "files").mockResolvedValue({
    machine: "local", path: ".", parent: ".", entries: [entry], parent_entries: [],
  })
  const preview = spyOn(api, "filePreview").mockResolvedValue({ kind: "text", content: "hello" })
  const onMachine = mock(() => {})
  const setup = await testRender(
    <FilesScreen machines={[{ name: "local", status: "online" }]} machine="local"
      width={120} height={30} keyboardEnabled onMachine={onMachine}
      setStatus={() => {}} onInteractionLockChange={() => {}} />,
    { width: 120, height: 30 },
  )
  try {
    await act(async () => { await setup.renderOnce() })
    expect(setup.captureCharFrame()).toContain("notes.txt")
    for (const key of ["y", "[", "]"]) {
      await act(async () => { setup.mockInput.pressKey(key) })
    }
    await setup.renderOnce()
    expect(setup.captureCharFrame()).toContain("copy: local:notes.txt")
    expect(onMachine).not.toHaveBeenCalled()
    expect(listing).toHaveBeenCalledTimes(1)
  } finally {
    setup.renderer.destroy()
    listing.mockRestore()
    preview.mockRestore()
  }
})
