import { expect, spyOn, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { FilesScreen } from "./files-screen"

test("directory preview lists every returned entry", async () => {
  const entries = Array.from({ length: 36 }, (_, index) => ({
    name: `entry-${String(index + 1).padStart(2, "0")}.txt`,
    path: `folder/entry-${String(index + 1).padStart(2, "0")}.txt`,
    type: "file" as const,
  }))
  const listing = spyOn(api, "files").mockResolvedValue({
    machine: "local", path: ".", parent: ".", parent_entries: [],
    entries: [{ name: "folder", path: "folder", type: "dir" }],
  })
  const preview = spyOn(api, "filePreview").mockResolvedValue({ kind: "directory", entries })
  const setup = await testRender(
    <FilesScreen machines={[{ name: "local", status: "online" }]} machine="local"
      width={120} height={60} keyboardEnabled onMachine={() => {}}
      setStatus={() => {}} onInteractionLockChange={() => {}} />,
    { width: 120, height: 60 },
  )
  try {
    for (let i = 0; i < 50; i++) {
      await act(async () => {
        await new Promise(resolve => setTimeout(resolve, 15))
        await setup.renderOnce()
      })
      if (setup.captureCharFrame().includes("entry-36.txt")) break
    }
    expect(setup.captureCharFrame()).toContain("36 visible entries")
    expect(setup.captureCharFrame()).toContain("entry-36.txt")
  } finally {
    await act(async () => { setup.renderer.destroy() })
    preview.mockRestore()
    listing.mockRestore()
  }
})
