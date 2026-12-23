import { afterEach, describe, expect, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { act } from "react"
import { RemoteInviteResultDialog, RemotesScreen, parseRemoteInviteInput } from "./remotes-screen"

const originalFetch = globalThis.fetch
const renderers: Array<{ destroy: () => void }> = []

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

afterEach(() => {
  globalThis.fetch = originalFetch
  const reactTestGlobal = globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean }
  reactTestGlobal.IS_REACT_ACT_ENVIRONMENT = false
  for (const renderer of renderers.splice(0)) renderer.destroy()
})

describe("RemoteInviteResultDialog", () => {
  test("keeps long join commands inside the command box without overlapping labels", async () => {
    const command =
      "curl -fsSL https://local-shell-mcp.fwerkor.eu.org/api/remote/join | bash -s -- --invite " +
      "lsmcp_inv_0123456789abcdefghijklmnopqrstuv --name build-host --workdir /workspace/project"
    const setup = await testRender(
      <RemoteInviteResultDialog
        width={100}
        invite={{
          code: "lsmcp_inv_0123456789abcdefghijklmnopqrstuv",
          command,
          expires_at: 1_800_000_000,
          join_url: "https://local-shell-mcp.fwerkor.eu.org/api/remote/join",
          ttl_s: 900,
        }}
      />,
      { width: 100, height: 26 },
    )
    renderers.push(setup.renderer)

    const reactTestGlobal = globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean }
    reactTestGlobal.IS_REACT_ACT_ENVIRONMENT = false
    await setup.renderOnce()
    const lines = setup.captureCharFrame().split("\n")
    const inviteLine = lines.findIndex((line) => line.includes("Invite ready"))
    const instructionLine = lines.findIndex((line) => line.includes("Run this command on the remote node:"))
    const tailLine = lines.findIndex((line) => line.includes("workspace/project"))
    const expiryLine = lines.findIndex((line) => line.includes("Enter/Esc close"))

    expect(inviteLine).toBeGreaterThanOrEqual(0)
    expect(instructionLine).toBe(inviteLine + 1)
    expect(tailLine).toBeGreaterThan(instructionLine)
    expect(expiryLine).toBeGreaterThan(tailLine)
    expect(lines[expiryLine]).toContain(String(new Date(1_800_000_000 * 1000).getFullYear()))
    expect(lines[tailLine]).not.toContain("└")
  })
})

test("refresh preserves the selected remote when a node is inserted before it", async () => {
  let names = ["worker-a", "worker-b"]
  globalThis.fetch = Object.assign(async () => success({
    machines: names.map(name => ({ name, status: "online" })),
    counts: { online: names.length }, enabled: true,
  }), { preconnect: originalFetch.preconnect })
  const setup = await testRender(
    <RemotesScreen width={120} height={30} keyboardEnabled
      setStatus={() => {}} onInteractionLockChange={() => {}}
      machine="local" onMachine={() => {}} onMachinesChanged={() => {}} />,
    { width: 120, height: 30 },
  )
  renderers.push(setup.renderer)
  await renderUntil(setup, () => setup.captureCharFrame().includes("worker-b"))
  await act(async () => { setup.mockInput.pressKey("j") })
  names = ["worker-0", ...names]
  await act(async () => { setup.mockInput.pressKey("r") })
  await renderUntil(setup, () => setup.captureCharFrame().includes("worker-0"))
  await act(async () => { setup.mockInput.pressKey("x") })
  await setup.renderOnce()
  expect(setup.captureCharFrame()).toContain("Reset worker-b?")
})

test("background refresh keeps the remotes controller ready", async () => {
  let calls = 0
  let release: (() => void) | undefined
  globalThis.fetch = Object.assign(async () => {
    calls += 1
    if (calls > 1) {
      await new Promise<void>((resolve) => {
        release = resolve
      })
    }
    return success({
      machines: [{ name: "worker-a", status: "online" }],
      counts: { online: 1 },
      enabled: true,
    })
  }, { preconnect: originalFetch.preconnect })
  const setup = await testRender(
    <RemotesScreen width={120} height={30} keyboardEnabled
      setStatus={() => {}} onInteractionLockChange={() => {}}
      machine="local" onMachine={() => {}} onMachinesChanged={() => {}} />,
    { width: 120, height: 30 },
  )
  renderers.push(setup.renderer)
  await renderUntil(setup, () => setup.captureCharFrame().includes("READY"))
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 4200))
  })
  await setup.renderOnce()
  expect(setup.captureCharFrame()).toContain("READY")
  expect(setup.captureCharFrame()).not.toContain("SYNCING")
  release?.()
})

describe("RemotesScreen reset confirmation", () => {
  test("submits one reset while the first confirmation request is still in flight", async () => {
    let resetCalls = 0
    let resolveReset: ((response: Response) => void) | undefined

    globalThis.fetch = ((raw: RequestInfo | URL, init?: RequestInit) => {
      const parsed = new URL(String(raw))
      if (parsed.pathname.endsWith("/api/ui/remotes") && (!init?.method || init.method === "GET")) {
        return Promise.resolve(success({
          machines: [{ name: "worker-a", status: "online", workdir: "/workspace" }],
          counts: { online: 1, offline: 0, total: 1 },
          enabled: true,
        }))
      }
      if (parsed.pathname.endsWith("/api/ui/remotes/reset") && init?.method === "POST") {
        resetCalls += 1
        return new Promise<Response>((resolve) => {
          resolveReset = resolve
        })
      }
      throw new Error(`Unexpected request: ${parsed.pathname}`)
    }) as typeof fetch

    const setup = await testRender(
      <RemotesScreen
        width={120}
        height={30}
        setStatus={() => {}}
        keyboardEnabled
        onInteractionLockChange={() => {}}
        machine="local"
        onMachine={() => {}}
        onMachinesChanged={() => {}}
      />,
      { width: 120, height: 30 },
    )
    renderers.push(setup.renderer)

    await renderUntil(setup, () => setup.captureCharFrame().includes("worker-a"))
    await act(async () => {
      setup.mockInput.pressKey("x")
      await setup.renderOnce()
    })
    await renderUntil(setup, () => setup.captureCharFrame().includes("Reset worker-a?"))

    await act(async () => {
      setup.mockInput.pressKey("y")
      setup.mockInput.pressKey("y")
      await Promise.resolve()
    })

    expect(resetCalls).toBe(1)
    resolveReset?.(success({ cancelled_jobs: 1, preserved_jobs: 0 }))
    await renderUntil(setup, () => !setup.captureCharFrame().includes("Reset worker-a?"))
  })
})

describe("RemotesScreen machine selection", () => {
  test("renaming the selected remote follows the new machine name", async () => {
    let names = ["worker-a"]
    const selected: string[] = []
    let bootstrapLoads = 0
    globalThis.fetch = ((raw: RequestInfo | URL, init?: RequestInit) => {
      const parsed = new URL(String(raw))
      if (parsed.pathname.endsWith("/api/ui/remotes") && (!init?.method || init.method === "GET")) {
        return Promise.resolve(success({
          machines: names.map((name) => ({ name, status: "online" })),
          counts: { online: names.length, offline: 0, total: names.length },
          enabled: true,
        }))
      }
      if (parsed.pathname.endsWith("/api/ui/remotes/rename") && init?.method === "POST") {
        const body = JSON.parse(String(init.body || "{}")) as { new_name?: string }
        names = [String(body.new_name || "")]
        return Promise.resolve(success({}))
      }
      throw new Error(`Unexpected request: ${parsed.pathname}`)
    }) as typeof fetch

    const setup = await testRender(
      <RemotesScreen
        width={120}
        height={30}
        setStatus={() => {}}
        keyboardEnabled
        onInteractionLockChange={() => {}}
        machine="worker-a"
        onMachine={(name) => { selected.push(name) }}
        onMachinesChanged={() => { bootstrapLoads += 1 }}
      />,
      { width: 120, height: 30 },
    )
    renderers.push(setup.renderer)
    await renderUntil(setup, () => setup.captureCharFrame().includes("worker-a"))
    await act(async () => {
      setup.mockInput.pressKey("e")
      await setup.renderOnce()
    })
    await renderUntil(setup, () => setup.captureCharFrame().includes("Rename remote"))
    await act(async () => {
      setup.mockInput.pressKey("u", { ctrl: true })
      await setup.mockInput.typeText("worker-b")
      setup.mockInput.pressEnter()
    })
    await renderUntil(setup, () => selected.includes("worker-b") && bootstrapLoads > 0)
    expect(selected).toEqual(["worker-b"])
    expect(bootstrapLoads).toBe(1)
  })

  test("revoking the selected remote returns Files and Terminals to local", async () => {
    let names = ["worker-a"]
    const selected: string[] = []
    let bootstrapLoads = 0
    globalThis.fetch = ((raw: RequestInfo | URL, init?: RequestInit) => {
      const parsed = new URL(String(raw))
      if (parsed.pathname.endsWith("/api/ui/remotes") && (!init?.method || init.method === "GET")) {
        return Promise.resolve(success({
          machines: names.map((name) => ({ name, status: "online" })),
          counts: { online: names.length, offline: 0, total: names.length },
          enabled: true,
        }))
      }
      if (parsed.pathname.endsWith("/api/ui/remotes/revoke") && init?.method === "POST") {
        names = []
        return Promise.resolve(success({}))
      }
      throw new Error(`Unexpected request: ${parsed.pathname}`)
    }) as typeof fetch

    const setup = await testRender(
      <RemotesScreen
        width={120}
        height={30}
        setStatus={() => {}}
        keyboardEnabled
        onInteractionLockChange={() => {}}
        machine="worker-a"
        onMachine={(name) => { selected.push(name) }}
        onMachinesChanged={() => { bootstrapLoads += 1 }}
      />,
      { width: 120, height: 30 },
    )
    renderers.push(setup.renderer)
    await renderUntil(setup, () => setup.captureCharFrame().includes("worker-a"))
    await act(async () => {
      setup.mockInput.pressKey("d")
      await setup.renderOnce()
    })
    await renderUntil(setup, () => setup.captureCharFrame().includes("Revoke worker-a?"))
    await act(async () => {
      setup.mockInput.pressKey("y")
    })
    await renderUntil(setup, () => selected.includes("local") && bootstrapLoads > 0)
    expect(selected).toEqual(["local"])
    expect(bootstrapLoads).toBe(1)
  })
})

describe("Remote invite input", () => {
  test.each([
    ["--ttl-s", "--ttl-s"],
    ["--max-uses --ttl-s 300", "--max-uses"],
    ['--ttl-s ""', "--ttl-s"],
    ["--ttl-s invalid", "--ttl-s"],
    ["--max-uses Infinity", "--max-uses"],
    ["host --workdir", "--workdir"],
    ["host --workdir --ttl-s 300", "--workdir"],
  ])("reports the invalid option in %s", (input, flag) => {
    expect(() => parseRemoteInviteInput(input)).toThrow(flag)
  })

  test.each(["'", '"'])("requires a closing %s in a quoted workdir", quote => {
    const input = `host --workdir ${quote}/srv/My  Projects`
    expect(parseRemoteInviteInput(input + quote + " --ttl-s 7200")).toMatchObject({
      workdir: "/srv/My  Projects", ttl_s: 7200,
    })
    expect(() => parseRemoteInviteInput(input + " --ttl-s 7200")).toThrow(/quote/i)
  })

  test("preserves legacy names and workdirs while allowing batch use and TTL flags", () => {
    expect(parseRemoteInviteInput("")).toEqual({ name: undefined, workdir: undefined, max_uses: undefined, ttl_s: undefined })
    expect(parseRemoteInviteInput("host /srv/work")).toEqual({ name: "host", workdir: "/srv/work", max_uses: undefined, ttl_s: undefined })
    expect(parseRemoteInviteInput("--max-uses 50 --ttl-s 604800")).toEqual({
      name: undefined, workdir: undefined, max_uses: 50, ttl_s: 604800,
    })
    expect(parseRemoteInviteInput("host /srv/work --ttl-s 7200")).toEqual({
      name: "host", workdir: "/srv/work", max_uses: undefined, ttl_s: 7200,
    })
    expect(parseRemoteInviteInput("--workdir /srv/work --max-uses 5")).toEqual({
      name: undefined, workdir: "/srv/work", max_uses: 5, ttl_s: undefined,
    })
    for (const input of [
      "--workdir /srv/My Projects --max-uses 5",
      '--workdir "/srv/My Projects" --max-uses 5',
      "--workdir '/srv/My Projects' --max-uses 5",
      "--workdir /srv/My\\ Projects --max-uses 5",
      "--max-uses 5 --workdir /srv/My Projects",
    ]) {
      expect(parseRemoteInviteInput(input)).toEqual({
        name: undefined, workdir: "/srv/My Projects", max_uses: 5, ttl_s: undefined,
      })
    }
    expect(parseRemoteInviteInput('host --workdir "/srv/My Projects" --ttl-s 7200')).toEqual({
      name: "host", workdir: "/srv/My Projects", max_uses: undefined, ttl_s: 7200,
    })
    expect(parseRemoteInviteInput('host "/srv/My Projects" --max-uses 1')).toEqual({
      name: "host", workdir: "/srv/My Projects", max_uses: 1, ttl_s: undefined,
    })
  })
})
