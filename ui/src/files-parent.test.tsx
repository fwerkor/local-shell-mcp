import { expect, spyOn, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { api } from "./api"
import { FilesScreen } from "./files-screen"

test.each(["failed", "retrying"])("parent navigation from a %s nested listing returns one level", async (state) => {
  const retry = Promise.withResolvers<void>()
  let attempts = 0
  const initial = Promise.withResolvers<void>()
  const listing = spyOn(api, "files").mockImplementation(async (machine, path) => {
    await initial.promise
    if (path === "src/private") {
      if (++attempts === 1) throw new Error("Directory unavailable")
      await retry.promise
      return { machine, path, parent: "src", parent_entries: [], entries: [] }
    }
    const name = path === "." ? "src" : "private"
    return {
      machine, path, parent: ".", parent_entries: [],
      entries: [{ name, path: path === "." ? name : "src/private", type: "dir" as const }],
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
    await act(async () => setup.mockInput.pressEnter())
    await act(async () => setup.mockInput.pressEnter())
    await act(async () => { await setup.renderOnce() })
    expect(setup.captureCharFrame()).toContain("Directory unavailable")
    if (state === "retrying") {
      await act(async () => setup.mockInput.pressKey("r"))
      expect(attempts).toBe(2)
    }
    await act(async () => setup.mockInput.pressKey("h"))
    await act(async () => retry.resolve())
    await act(async () => { await setup.renderOnce() })
    expect(listing.mock.calls.at(-1)?.[1]).toBe("src")
    expect(setup.captureCharFrame()).toContain("Selected · private")
  } finally {
    await act(async () => { setup.renderer.destroy() })
    preview.mockRestore()
    listing.mockRestore()
  }
})
