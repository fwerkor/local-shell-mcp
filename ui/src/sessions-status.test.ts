import { describe, expect, test } from "bun:test"
import { sessionListStatus } from "./sessions-screen"

describe("session list status", () => {
  test("keeps completed and cancelled readable in the state column", () => {
    expect(sessionListStatus("completed")).toBe("completed")
    expect(sessionListStatus("cancelled")).toBe("cancelled")
    expect(sessionListStatus("active")).toBe("active   ")
    expect(sessionListStatus("stale")).toBe("stale    ")
    expect(sessionListStatus("something-longer")).toBe("something")
  })
})
