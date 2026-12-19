import { afterEach, describe, expect, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act, useState } from "react"
import { AuditScreen } from "./audit-screen"

const originalFetch = globalThis.fetch
const renderers: Array<{ destroy: () => void }> = []

test("unpaired audit ends keep their known outcomes and durations", async () => {
  const entries = [
    { id: "a", ok: false, status: "unpaired", duration_ms: 0 },
    { id: "b", ok: true, status: "unpaired", duration_ms: 60_000 },
    { id: "c", status: "running" },
  ].map(entry => ({ ...entry, ts: 1, event: "mcp_tool_call", node: "local",
    paired: false, operation: "files", tool: entry.id }))
  globalThis.fetch = (async (raw: RequestInfo | URL) => {
    const url = new URL(String(raw))
    if (url.pathname.endsWith("/audit/detail")) {
      return success(entries.find(entry => entry.id === url.searchParams.get("id")))
    }
    return success({ entries, count: entries.length, total_matched: entries.length })
  }) as typeof fetch
  const setup = await testRender(
    <AuditScreen machines={[]} width={180} height={34} keyboardEnabled
      setStatus={() => {}} onInteractionLockChange={() => {}} />,
    { width: 180, height: 34 },
  )
  renderers.push(setup.renderer)
  const frame = () => setup.captureCharFrame()
  await renderUntil(setup, () => frame().includes("0 ms"))
  expect(frame()).toContain("FAILED (UNPAIRED)")
  await act(async () => { setup.mockInput.pressKey("j") })
  await renderUntil(setup, () => frame().includes("60.00 s"))
  expect(frame()).toContain("SUCCESS (UNPAIRED)")
  await act(async () => { setup.mockInput.pressKey("j") })
  await renderUntil(setup, () => frame().includes("RUNNING"))
  expect(frame()).not.toContain("60.00 s")
})

test("a failed audit detail is distinguishable from an empty record", async () => {
  const entries = ["first", "second"].map(id => ({
    id, ts: 1, event: "tool_call", node: "local", operation: "files", tool: id,
  }))
  globalThis.fetch = (async (raw: RequestInfo | URL) => {
    const url = new URL(String(raw))
    if (url.pathname.endsWith("/audit/detail")) {
      if (url.searchParams.get("id") === "first") return new Response("offline", { status: 503 })
      return success({ ...entries[1], output: "Second result" })
    }
    return success({ entries, count: 2, total_matched: 2 })
  }) as typeof fetch
  const setup = await testRender(
    <AuditScreen machines={[]} width={180} height={34} keyboardEnabled
      setStatus={() => {}} onInteractionLockChange={() => {}} />,
    { width: 180, height: 34 },
  )
  renderers.push(setup.renderer)
  await renderUntil(setup, () => setup.captureCharFrame().includes("Call details unavailable"))
  expect(setup.captureCharFrame()).not.toContain("No return value recorded")
  await act(async () => { setup.mockInput.pressKey("j") })
  await renderUntil(setup, () => setup.captureCharFrame().includes("Second result"))
  expect(setup.captureCharFrame()).not.toContain("Call details unavailable")
})

function success(data: unknown): Response {
  return new Response(JSON.stringify({ ok: true, message: "", data }), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  })
}

async function renderUntil(
  setup: { renderOnce: () => Promise<void>; captureCharFrame: () => string },
  predicate: () => boolean,
  attempts = 30,
): Promise<void> {
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    await act(async () => {
      await Promise.resolve()
      await setup.renderOnce()
    })
    if (predicate()) return
    await new Promise((resolve) => setTimeout(resolve, 0))
  }
  throw new Error("Timed out waiting for OpenTUI state")
}

test("reloading the same audit record keeps the previous detail visible", async () => {
  const entry = { id: "call:1", ts: 1, event: "tool_call", node: "local",
    operation: "files", tool: "read", detail_revision: 1 }
  let releaseReload: (() => void) | undefined
  let detailCalls = 0
  globalThis.fetch = (async (raw: RequestInfo | URL) => {
    if (new URL(String(raw)).pathname.endsWith("/audit/detail")) {
      detailCalls += 1
      if (detailCalls > 1) {
        await new Promise<void>(resolve => { releaseReload = resolve })
      }
      return success({ ...entry, output: "Stable output" })
    }
    return success({ entries: [entry], count: 1, total_matched: 1 })
  }) as typeof fetch
  const setup = await testRender(
    <AuditScreen machines={[]} width={180} height={34} keyboardEnabled
      setStatus={() => {}} onInteractionLockChange={() => {}} />,
    { width: 180, height: 34 },
  )
  renderers.push(setup.renderer)
  await renderUntil(setup, () => setup.captureCharFrame().includes("Stable output"))
  await act(async () => { setup.mockInput.pressKey("r") })
  await renderUntil(setup, () => detailCalls > 1)
  expect(setup.captureCharFrame()).toContain("Stable output")
  await act(async () => { releaseReload?.() })
  await renderUntil(setup, () => setup.captureCharFrame().includes("Stable output"))
})

test("manual refresh recovers detail for the same audit revision", async () => {
  const entry = { id: "call:1", ts: 1, event: "tool_call", node: "local",
    operation: "files", tool: "read", detail_revision: 1 }
  let available = false
  let status = ""
  globalThis.fetch = (async (raw: RequestInfo | URL) => {
    if (new URL(String(raw)).pathname.endsWith("/audit/detail")) {
      return available
        ? success({ ...entry, output: { message: "Recovered output" } })
        : new Response("unavailable", { status: 503 })
    }
    return success({ entries: [entry], count: 1, total_matched: 1 })
  }) as typeof fetch
  const setup = await testRender(
    <AuditScreen machines={[]} width={180} height={34} keyboardEnabled
      setStatus={message => { status = message }} onInteractionLockChange={() => {}} />,
    { width: 180, height: 34 },
  )
  renderers.push(setup.renderer)
  await renderUntil(setup, () => status.startsWith("Audit detail:"))
  available = true
  await act(async () => { setup.mockInput.pressKey("r") })
  await renderUntil(setup, () => setup.captureCharFrame().includes("Recovered output"))
})

afterEach(() => {
  globalThis.fetch = originalFetch
  const reactTestGlobal = globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean }
  reactTestGlobal.IS_REACT_ACT_ENVIRONMENT = false
  for (const renderer of renderers.splice(0)) renderer.destroy()
})

test("machine list updates preserve the selected audit node", async () => {
  const requestedNodes: string[] = []
  globalThis.fetch = (async (raw: RequestInfo | URL) => {
    requestedNodes.push(new URL(String(raw)).searchParams.get("node") || "")
    return success({ entries: [], count: 0, total_matched: 0 })
  }) as typeof fetch

  let updateMachines!: (names: string[]) => void
  function Screen() {
    const [names, setNames] = useState(["worker-b"])
    updateMachines = setNames
    return <AuditScreen machines={names.map(name => ({ name, status: "online" }))}
      width={120} height={34} keyboardEnabled setStatus={() => {}} onInteractionLockChange={() => {}} />
  }
  const setup = await testRender(<Screen />, { width: 120, height: 34 })
  renderers.push(setup.renderer)
  await act(async () => { setup.mockInput.pressKey("n") })
  await renderUntil(setup, () => requestedNodes.at(-1) === "worker-b")
  await act(async () => { updateMachines(["worker-a", "worker-b"]) })
  await act(async () => { setup.mockInput.pressKey("r") })
  expect(requestedNodes.at(-1)).toBe("worker-b")
  await act(async () => { setup.mockInput.pressKey("n") })
  expect(requestedNodes.at(-1)).toBe("")
})

describe("AuditScreen pane navigation", () => {
  test("scrolls the active result pane instead of changing the selected call", async () => {
    let detailCalls = 0
    const output = Object.fromEntries(
      Array.from({ length: 40 }, (_, index) => [`result_${String(index).padStart(2, "0")}`, `value-${index}`]),
    )
    const input = Object.fromEntries(
      Array.from({ length: 40 }, (_, index) => [`request_${String(index).padStart(2, "0")}`, `value-${index}`]),
    )

    globalThis.fetch = ((raw: RequestInfo | URL) => {
      const parsed = new URL(String(raw))
      const path = parsed.pathname.replace("/api/ui", "")
      if (path === "/audit") {
        return Promise.resolve(success({
          entries: [{
            id: "call:1",
            ts: 1,
            event: "tool_call",
            node: "local",
            operation: "files",
            tool: "read",
            status: "success",
            ok: true,
            paired: true,
          }],
          count: 1,
          total_matched: 1,
        }))
      }
      if (path === "/audit/detail") {
        detailCalls += 1
        return Promise.resolve(success({
            id: "call:1",
            ts: 1,
            event: "tool_call",
            node: "local",
            operation: "files",
            tool: "read",
            status: "success",
            ok: true,
            paired: true,
            source_events: ["tool_call_start", "tool_call_end"],
            input,
          output,
        }))
      }
      throw new Error(`Unexpected request: ${parsed.pathname}${parsed.search}`)
    }) as typeof fetch

    const setup = await testRender(
      <AuditScreen
        machines={[{ name: "local", status: "online" }]}
        width={180}
        height={34}
        setStatus={() => {}}
        keyboardEnabled
        onInteractionLockChange={() => {}}
      />,
      { width: 180, height: 34 },
    )
    renderers.push(setup.renderer)

    await renderUntil(
      setup,
      () => detailCalls >= 1 && setup.captureCharFrame().includes("result_00"),
    )

    await act(async () => {
      setup.mockInput.pressTab()
      await setup.renderOnce()
    })
    await renderUntil(setup, () => setup.captureCharFrame().includes("j scroll down"))
    for (let index = 0; index < 12; index += 1) {
      await act(async () => {
        setup.mockInput.pressKey("j")
        await setup.renderOnce()
      })
    }

    const scrolled = setup.captureCharFrame()
    expect(scrolled).not.toContain("result_00")
    expect(scrolled).toContain("result_12")
    expect(scrolled).toContain("read")
  })
})

test("a failed node filter hides records from the previous query", async () => {
  const entry = { id: "call:1", ts: 1, event: "tool_call", node: "other", operation: "files", tool: "old-record" }
  let filteredRequests = 0
  globalThis.fetch = (async (raw: RequestInfo | URL) => {
    const url = new URL(String(raw))
    if (url.pathname.endsWith("/audit/detail")) return success(entry)
    if (url.searchParams.get("node") === "local") {
      filteredRequests++
      return new Response("unavailable", { status: 503 })
    }
    return success({ entries: [entry], count: 1, total_matched: 1 })
  }) as typeof fetch
  const setup = await testRender(
    <AuditScreen machines={[{ name: "local", status: "online" }]} width={180} height={34}
      setStatus={() => {}} keyboardEnabled onInteractionLockChange={() => {}} />,
    { width: 180, height: 34 },
  )
  renderers.push(setup.renderer)
  await renderUntil(setup, () => setup.captureCharFrame().includes("old-record"))
  await act(async () => { setup.mockInput.pressKey("n") })
  await renderUntil(setup, () => filteredRequests > 0)
  const frame = setup.captureCharFrame()
  expect(frame).not.toContain("old-record")
  expect(frame).toContain("Audit unavailable")
})
