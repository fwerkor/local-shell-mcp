import { describe, expect, test } from "bun:test"
import { areaChart, clampPercent, dashboardLayout, formatActivityTime, formatDuration, formatRate, resample, sparkline, trendRangeLabel, truncate } from "./dashboard-utils"

describe("dashboard responsive layout", () => {
  test("uses the rich wide layout only when both dimensions allow it", () => {
    expect(dashboardLayout(198, 52)).toBe("wide")
    expect(dashboardLayout(198, 30)).toBe("desktop")
    expect(dashboardLayout(140, 40)).toBe("desktop")
    expect(dashboardLayout(96, 28)).toBe("compact")
    expect(dashboardLayout(70, 20)).toBe("minimal")
  })
})

describe("dashboard trends", () => {
  test("resamples data to the exact viewport width", () => {
    expect(resample([0, 100], 5)).toEqual([0, 25, 50, 75, 100])
    expect(resample([42], 3)).toEqual([42, 42, 42])
  })

  test("renders bounded sparklines and filled area charts", () => {
    expect(sparkline([0, 25, 50, 75, 100], 5)).toHaveLength(5)
    const chart = areaChart([0, 50, 100], 9, 4)
    expect(chart).toHaveLength(4)
    expect(chart.every((row) => row.length === 9)).toBe(true)
    expect(chart.join("")) .toContain("█")
  })

  test("keeps unavailable percent readings distinct from idle and recovered samples", () => {
    const samples = [0, null, undefined, 100].map(clampPercent)
    expect(sparkline(samples, 4)).toBe("▁··█")
    expect(areaChart(samples, 7, 2)).toEqual(["      █", "      █"])
  })

  test("leaves a gap for a non-finite sample instead of a blank or full bar", () => {
    const line = sparkline([0, Number.NaN, 100], 3)
    expect(line).toHaveLength(3)
    expect(line).toContain("·")
    expect(line).not.toContain("undefined")
    const chart = areaChart([Number.POSITIVE_INFINITY], 4, 2)
    expect(chart.every((row) => row.trim() === "")).toBe(true)
  })
})

describe("dashboard formatting", () => {
  test("shows local activity times in a five-column 24-hour clock", () => {
    for (const [hour, expected] of [[0, "00:05"], [9, "09:05"], [13, "13:05"]] as const) {
      const timestamp = new Date(2026, 11, 13, hour, 5, 30).getTime() / 1000
      expect(formatActivityTime(timestamp)).toBe(expected)
    }
    expect(formatActivityTime(Number.NaN)).toBe("--:--")
    expect(formatActivityTime(null)).toBe("--:--")
    expect(formatActivityTime(undefined)).toBe("--:--")
  })

  test("formats time and transfer rates compactly", () => {
    expect(formatDuration(65)).toBe("1m 5s")
    expect(formatDuration(90_000)).toBe("1d 1h")
    expect(formatRate(1536)).toBe("1.5 KiB/s")
    expect(trendRangeLabel([10])).toBe("live")
    expect(trendRangeLabel([10, 43])).toBe("-33s")
    expect(trendRangeLabel([10, 190])).toBe("-3m")
  })

  test("trend labels retain partial minutes across the rolling sample window", () => {
    const samples = Array.from({ length: 72 }, (_, index) => 100 + index * 3)
    expect(trendRangeLabel(samples)).toBe("-3m 33s")
    expect(trendRangeLabel(samples.slice(0, 31))).toBe("-1m 30s")
    expect(trendRangeLabel([100, 159.8])).toBe("-1m")
    expect(trendRangeLabel([100, 160.7])).toBe("-1m 1s")
    expect(trendRangeLabel([100, Number.NaN])).toBe("live")
  })

  test("truncates without exceeding the available width", () => {
    expect(truncate("dashboard", 6)).toBe("dashb…")
    expect(truncate("ok", 6)).toBe("ok")
    expect(truncate("状态", 4)).toBe("状态")
    expect(truncate("状态栏", 4)).toBe("状…")
    expect(truncate("A👩‍💻BC", 4)).toBe("A👩‍💻…")
    expect(truncate("e\u0301ab", 2)).toBe("e\u0301…")
  })
})
