import { describe, expect, test } from "bun:test"
import { inviteResultAction, remoteSystemInfo, remoteVersion } from "./remotes-utils"
import type { Machine } from "./types"

function machine(info?: Record<string, unknown>): Machine {
  return { name: "worker", status: "online", info }
}

describe("remote invite dialog", () => {
  test("copies the join command with c and closes with enter or escape", () => {
    expect(inviteResultAction("c", true)).toBe("copy")
    expect(inviteResultAction("c", false)).toBeNull()
    expect(inviteResultAction("escape", true)).toBe("close")
    expect(inviteResultAction("return", false)).toBe("close")
    expect(inviteResultAction("r", true)).toBeNull()
  })
})

describe("remote metadata", () => {
  test("formats the worker runtime version", () => {
    expect(remoteVersion(machine({ lsm_version: "3.0.4" }))).toBe("3.0.4")
    expect(remoteVersion(machine())).toBe("—")
    expect(remoteVersion(machine({ lsm_version: 304 }))).toBe("—")
  })

  test("keeps the version out of the generic system information block", () => {
    expect(remoteSystemInfo(machine({ hostname: "node", lsm_version: "3.0.4" }))).toEqual({
      hostname: "node",
    })
  })
})
