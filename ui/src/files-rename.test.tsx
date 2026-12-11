import { expect, spyOn, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { FilesScreen } from "./files-screen"

test("rename keeps the renamed entry selected after the listing reorders", async () => {
  const mutate = spyOn(api, "fileAction").mockResolvedValue({ destination: "bz" })
  const listing = spyOn(api, "files").mockImplementation(async (machine, path) => ({
    machine, path, parent: ".", parent_entries: [],
    entries: [mutate.mock.calls.length ? "bz" : "b", "ba"].sort().map(name => ({ name, path: name, type: "file" as const })),
  }))
  const preview = spyOn(api, "filePreview").mockResolvedValue({ kind: "text", content: "" })
  const setup = await testRender(
    <FilesScreen machines={[{ name: "local", status: "online" }]} machine="local"
      width={120} height={30} keyboardEnabled onMachine={() => {}}
      setStatus={() => {}} onInteractionLockChange={() => {}} />,
    { width: 120, height: 30 },
  )
  try {
    await act(async () => { await setup.renderOnce() })
    await act(async () => { setup.mockInput.pressKey("r") })
    await act(async () => { setup.mockInput.pressKey("z") })
    await act(async () => { setup.mockInput.pressEnter() })
    await act(async () => { await setup.renderOnce() })
    expect(mutate).toHaveBeenCalledWith("rename", { machine: "local", path: "b", destination: "bz" })
    expect(setup.captureCharFrame()).toContain("Selected · bz")
  } finally {
    await act(async () => { setup.renderer.destroy() })
    preview.mockRestore()
    mutate.mockRestore()
    listing.mockRestore()
  }
})
