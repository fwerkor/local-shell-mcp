import { describe, expect, test } from "bun:test"
import {
  webClipboardClearSequence,
  webClipboardSequence,
} from "./clipboard-protocol"

describe("web clipboard protocol", () => {
  test("encodes shell commands without exposing control characters", () => {
    const command = "curl -fsSL https://example.test/join | bash -s -- --name 测试节点"
    const sequence = webClipboardSequence(command)

    expect(sequence).toStartWith("\u001b]777;")
    expect(sequence).toEndWith("\u0007")
    expect(sequence).toContain(encodeURIComponent(command))
    expect(sequence).not.toContain(command)
  })

  test("clears a previously published command", () => {
    expect(webClipboardClearSequence()).toBe("\u001b]777;local-shell-mcp;clipboard;clear\u0007")
  })
})
