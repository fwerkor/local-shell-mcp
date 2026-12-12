import { expect, spyOn, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { FilesScreen } from "./files-screen"

test("refresh reloads the preview even if the selected path stays the same", async () => {
  const listing = spyOn(api, "files").mockImplementation(async () => ({
    machine: "local", path: ".", parent: ".", parent_entries: [],
    entries: [{ name: "notes.txt", path: "notes.txt", type: "file" }],
  }))
  let content = "first revision"
  const preview = spyOn(api, "filePreview").mockImplementation(async () => ({ kind: "text", content }))
  const setup = await testRender(
    <FilesScreen machines={[{ name: "local", status: "online" }]} machine="local"
      width={120} height={30} keyboardEnabled onMachine={() => {}}
      setStatus={() => {}} onInteractionLockChange={() => {}} />,
    { width: 120, height: 30 },
  )
  async function waitForContent(expected: string) {
    for (let i = 0; i < 50; i++) {
      await act(async () => {
        await new Promise(resolve => setTimeout(resolve, 15))
        await setup.renderOnce()
      })
      if (setup.captureCharFrame().includes(expected)) return
    }
    expect(setup.captureCharFrame()).toContain(expected)
  }
  try {
    await waitForContent("first revision")
    preview.mockRejectedValueOnce(new Error("Read permission denied"))
    await act(async () => { setup.mockInput.pressKey("r", { shift: true }) })
    await waitForContent("Read permission denied")
    expect(setup.captureCharFrame()).not.toContain("first revision")
    content = "second revision"
    await act(async () => { setup.mockInput.pressKey("r", { shift: true }) })
    expect(listing).toHaveBeenCalledTimes(3)
    await waitForContent("second revision")
  } finally {
    await act(async () => { setup.renderer.destroy() })
    preview.mockRestore()
    listing.mockRestore()
  }
})
