import type { Renderable, ScrollBoxRenderable } from "@opentui/core"
import { useKeyboard } from "@opentui/react"
import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { api, formatError } from "./api"
import {
  AUDIT_OPERATIONS,
  auditListLayout,
  auditStackedVisibleRows,
  auditInput,
  auditOutput,
  fitAuditColumn,
  formatAuditValue,
  selectionAfterRefresh,
} from "./audit-utils"
import { EmptyState, KeyHint, Loading, Modal, Panel, useVisibleRows } from "./components"
import { ImagePreviewView } from "./image-preview-view"
import { handleSelectionScroll } from "./mouse"
import { cyclePane, scrollPaneForKey } from "./pane-navigation"
import { clampIndex, nextPreviewMeasurement } from "./state-utils"
import { HighlightedText } from "./syntax-highlight"
import { parseTerminalCellAspect } from "./terminal-geometry"
import { screenTheme, theme } from "./theme"
import type { AuditEntry, Machine } from "./types"

const colors = screenTheme.Audit
const terminalCellAspect = parseTerminalCellAspect(process.env.LOCAL_SHELL_MCP_UI_CELL_ASPECT)

type AuditDialog = { type: "none" } | { type: "search" } | { type: "event" } | { type: "session" }
type AuditPane = "list" | "output" | "input"
const AUDIT_PANES = ["list", "output", "input"] as const satisfies readonly AuditPane[]

const TIME_RANGES = [
  { label: "15m", seconds: 15 * 60 },
  { label: "1h", seconds: 60 * 60 },
  { label: "24h", seconds: 24 * 60 * 60 },
  { label: "7d", seconds: 7 * 24 * 60 * 60 },
  { label: "All", seconds: 0 },
]

function auditOutcome(entry: AuditEntry): "FAILED" | "SUCCESS" | undefined {
  if (entry.ok === false || entry.error || entry.status === "failed") return "FAILED"
  if (entry.ok === true || entry.status === "success") return "SUCCESS"
}

function entryColor(entry: AuditEntry): string {
  const outcome = auditOutcome(entry)
  if (outcome === "FAILED") return theme.red
  if (outcome === "SUCCESS") return theme.green
  if (entry.paired === false || entry.event.endsWith("_start")) return theme.yellow
  return theme.muted
}

function statusLabel(entry: AuditEntry): string {
  const outcome = auditOutcome(entry)
  if (outcome) return entry.paired === false ? `${outcome} (UNPAIRED)` : outcome
  if (entry.paired === false) return entry.status === "running" ? "RUNNING" : "UNPAIRED"
  return entry.status?.toUpperCase() || "EVENT"
}

function durationLabel(entry: AuditEntry): string {
  if (typeof entry.duration_ms !== "number") return ""
  if (entry.duration_ms < 1000) return `${entry.duration_ms} ms`
  return `${(entry.duration_ms / 1000).toFixed(2)} s`
}

export function AuditScreen({
  machines,
  width,
  height,
  setStatus,
  keyboardEnabled,
  onInteractionLockChange,
}: {
  machines: Machine[]
  width: number
  height: number
  setStatus: (message: string) => void
  keyboardEnabled: boolean
  onInteractionLockChange: (locked: boolean) => void
}) {
  const [entries, setEntries] = useState<AuditEntry[]>([])
  const [selected, setSelected] = useState(0)
  const [selectedNode, setSelectedNode] = useState("")
  const [operationIndex, setOperationIndex] = useState(0)
  const [timeIndex, setTimeIndex] = useState(2)
  const [sort, setSort] = useState<"asc" | "desc">("desc")
  const [search, setSearch] = useState("")
  const [event, setEvent] = useState("")
  const [session, setSession] = useState("")
  const [dialog, setDialog] = useState<AuditDialog>({ type: "none" })
  const [loading, setLoading] = useState(true)
  const [loaded, setLoaded] = useState(false)
  const [detailError, setDetailError] = useState<{ id: string; message: string } | null>(null)
  const [detail, setDetail] = useState<AuditEntry | null>(null)
  const [activePane, setActivePane] = useState<AuditPane>("list")
  const [previewBounds, setPreviewBounds] = useState({ columns: 8, rows: 4 })
  const refreshRequest = useRef(0)
  const refreshController = useRef<AbortController | null>(null)
  const [detailRefresh, setDetailRefresh] = useState(0)
  const detailRequest = useRef(0)
  const detailController = useRef<AbortController | null>(null)
  const entriesRef = useRef<AuditEntry[]>([])
  const selectedRef = useRef(0)
  const measuredPreviewViewport = useRef("")
  const outputScrollRef = useRef<ScrollBoxRenderable | null>(null)
  const inputScrollRef = useRef<ScrollBoxRenderable | null>(null)

  const nodes = useMemo(() => ["", ...machines.map((machine) => machine.name)], [machines])
  const selectedOperation = AUDIT_OPERATIONS[operationIndex] || ""
  const timeRange = TIME_RANGES[timeIndex] || TIME_RANGES[2]!
  const current = entries[selected]
  const displayed = detail?.id === current?.id ? detail : current
  const narrow = width < 70
  const horizontal = width >= 110
  const listLayout = useMemo(() => auditListLayout(entries, width), [entries, width])
  const stackedDetailHeight = Math.max(14, Math.floor(height * 0.42))
  const hasFilterSummary = Boolean(search || event || session)
  const tableHeight = horizontal
    ? Math.max(6, height - 15)
    : auditStackedVisibleRows(height, stackedDetailHeight, hasFilterSummary)
  const { rows, start } = useVisibleRows(entries, selected, tableHeight)
  const previewViewport = `${width}x${height}:${horizontal ? `split-${listLayout.paneWidth}` : "stacked"}:${hasFilterSummary ? "filtered" : "plain"}`

  const selectIndex = useCallback((next: number | ((value: number) => number)) => {
    const resolved = typeof next === "function" ? next(selectedRef.current) : next
    selectedRef.current = resolved
    setSelected(resolved)
  }, [])

  const cycleNode = () => setSelectedNode((name) => nodes[(nodes.indexOf(name) + 1) % nodes.length]!)
  const cycleOperation = () => setOperationIndex((value) => (value + 1) % AUDIT_OPERATIONS.length)
  const cycleTime = () => setTimeIndex((value) => (value + 1) % TIME_RANGES.length)
  const toggleSort = () => setSort((value) => (value === "desc" ? "asc" : "desc"))
  const clearFilters = () => {
    setSearch("")
    setEvent("")
    setSession("")
    setSelectedNode("")
    setOperationIndex(0)
    setTimeIndex(2)
  }

  const refresh = useCallback(async (force = false) => {
    if (refreshController.current && !force) return
    refreshController.current?.abort()
    const controller = new AbortController()
    refreshController.current = controller
    const requestId = ++refreshRequest.current
    setLoading(true)
    try {
      const now = Date.now() / 1000
      const payload = await api.audit(
        {
          limit: 800,
          node: selectedNode,
          operation: selectedOperation,
          event,
          session,
          search,
          start_ts: timeRange.seconds ? now - timeRange.seconds : undefined,
          sort,
        },
        controller.signal,
      )
      if (requestId !== refreshRequest.current || controller.signal.aborted) return
      const nextSelected = selectionAfterRefresh(entriesRef.current, selectedRef.current, payload.entries)
      entriesRef.current = payload.entries
      selectedRef.current = nextSelected
      setEntries(payload.entries)
      setSelected(nextSelected)
      setLoaded(true)
      if (force) setDetailRefresh(value => value + 1)
      setStatus(`Audit: ${payload.total_matched} matching calls and events`)
    } catch (error) {
      if (requestId === refreshRequest.current && !controller.signal.aborted) {
        setStatus(`Audit: ${formatError(error)}`)
      }
    } finally {
      if (refreshController.current === controller) refreshController.current = null
      if (requestId === refreshRequest.current) setLoading(false)
    }
  }, [event, search, selectedNode, selectedOperation, session, setStatus, sort, timeRange.seconds])

  useEffect(() => {
    refreshRequest.current += 1
    setEntries([])
    setLoaded(false)
    void refresh()
    return () => {
      refreshRequest.current += 1
      refreshController.current?.abort()
      refreshController.current = null
    }
  }, [refresh])

  useEffect(() => {
    detailController.current?.abort()
    const controller = new AbortController()
    detailController.current = controller
    const requestId = ++detailRequest.current
    setDetailError(null)
    if (!current?.id) {
      setDetail(null)
      return () => controller.abort()
    }
    void api
      .auditDetail(
        current.id,
        previewBounds.columns,
        previewBounds.rows,
        terminalCellAspect,
        controller.signal,
      )
      .then((entry) => {
        if (requestId === detailRequest.current && !controller.signal.aborted) setDetail(entry)
      })
      .catch((error) => {
        if (requestId === detailRequest.current && !controller.signal.aborted) {
          const message = formatError(error)
          setDetailError({ id: current.id!, message })
          setStatus(`Audit detail: ${message}`)
        }
      })
    return () => {
      detailRequest.current += 1
      controller.abort()
      if (detailController.current === controller) detailController.current = null
    }
  }, [
    current?.id,
    current?.paired,
    current?.status,
    current?.detail_revision,
    detailRefresh,
    previewBounds.columns,
    previewBounds.rows,
    setStatus,
  ])

  useEffect(() => {
    onInteractionLockChange(dialog.type !== "none")
    return () => onInteractionLockChange(false)
  }, [dialog.type, onInteractionLockChange])

  useEffect(() => {
    const timer = setInterval(() => void refresh(), 5_000)
    return () => clearInterval(timer)
  }, [refresh])

  useEffect(() => {
    outputScrollRef.current?.scrollTo(0)
    inputScrollRef.current?.scrollTo(0)
  }, [displayed?.id])

  const cycleActivePane = (delta = 1) => {
    setActivePane((value) => cyclePane(AUDIT_PANES, value, delta))
  }

  const moveOrScroll = (key: { name: string; shift?: boolean }) => {
    if (activePane === "list") {
      if (key.name === "j" || key.name === "down") {
        selectIndex((value) => clampIndex(value + 1, entries.length))
        return true
      }
      if (key.name === "k" || key.name === "up") {
        selectIndex((value) => Math.max(0, value - 1))
        return true
      }
      return false
    }
    return scrollPaneForKey(activePane === "output" ? outputScrollRef.current : inputScrollRef.current, key)
  }

  useKeyboard((key) => {
    if (!keyboardEnabled) return
    if (dialog.type !== "none") {
      if (key.name === "escape") setDialog({ type: "none" })
      return
    }
    if (key.name === "tab") {
      key.preventDefault()
      cycleActivePane(key.shift ? -1 : 1)
    } else if (key.name === "left") cycleActivePane(-1)
    else if (key.name === "right") cycleActivePane(1)
    else if (moveOrScroll(key)) return
    else if (key.name === "n") cycleNode()
    else if (key.name === "o") cycleOperation()
    else if (key.name === "t") cycleTime()
    else if (key.name === "s") toggleSort()
    else if (key.name === "/") setDialog({ type: "search" })
    else if (key.name === "e") setDialog({ type: "event" })
    else if (key.name === "i") setDialog({ type: "session" })
    else if (key.name === "c") clearFilters()
    else if (key.name === "r") void refresh(true)
  })

  const footerLocked = !keyboardEnabled || dialog.type !== "none"
  const applyDialog = (value: unknown) => {
    const submitted = typeof value === "string" ? value : ""
    if (dialog.type === "search") setSearch(submitted.trim())
    else if (dialog.type === "event") setEvent(submitted.trim())
    else if (dialog.type === "session") setSession(submitted.trim())
    setDialog({ type: "none" })
  }

  const outputText = displayed
    ? formatAuditValue(auditOutput(displayed), "No return value recorded")
    : ""
  const inputText = displayed ? formatAuditValue(auditInput(displayed), "No input recorded") : ""
  const duration = displayed ? durationLabel(displayed) : ""
  const detailHeight = horizontal ? "100%" : stackedDetailHeight

  return (
    <box style={{ flexGrow: 1, flexDirection: "column", gap: 1 }}>
      {width < 82 ? (
        <Panel title="Filters" active accent={colors.accent} activeBackground={colors.panel} style={{ height: 3, alignItems: "center", justifyContent: "center" }}>
          <box style={{ flexDirection: "row" }}>
            <text onMouseDown={cycleNode} fg={colors.accent} content={`N:${selectedNode || "*"}  `} />
            <text onMouseDown={cycleOperation} fg={theme.blue} content={`O:${selectedOperation || "*"}  `} />
            <text onMouseDown={cycleTime} fg={theme.yellow} content={`T:${timeRange.label}  `} />
            <text onMouseDown={toggleSort} fg={theme.magenta} content={`S:${sort.slice(0, 1).toUpperCase()}`} />
          </box>
        </Panel>
      ) : (
        <box style={{ height: 4, flexDirection: "row", gap: 1 }}>
          {[
            { title: "Node", value: selectedNode || "All", color: colors.accent, action: cycleNode },
            { title: "Operation", value: selectedOperation || "All", color: theme.blue, action: cycleOperation },
            { title: "Time", value: timeRange.label, color: theme.yellow, action: cycleTime },
            { title: "Sort", value: sort.toUpperCase(), color: theme.magenta, action: toggleSort },
          ].map(({ title, value, color, action }) => (
            <Panel key={title} title={title} active accent={colors.accent} activeBackground={colors.panel} onMouseDown={action} style={{ flexGrow: 1, alignItems: "center", justifyContent: "center" }}>
              <text fg={color} attributes={1} content={value} />
            </Panel>
          ))}
        </box>
      )}
      {(search || event || session) && (
        <box style={{ height: 2, flexDirection: "row", paddingLeft: 1, alignItems: "center", backgroundColor: theme.panelAlt }}>
          <text fg={theme.faint} content="Filters  " />
          {search && <text fg={colors.accent} content={`search:${search}  `} />}
          {event && <text fg={theme.blue} content={`event:${event}  `} />}
          {session && <text fg={theme.yellow} content={`session:${session}  `} />}
        </box>
      )}
      <box style={{ flexGrow: 1, flexDirection: horizontal ? "row" : "column", gap: 1 }}>
        <Panel
          title={`Audit records · ${loaded ? entries.length : "—"}${loading ? " · syncing" : ""}`}
          active={activePane === "list"}
          accent={colors.accent}
          activeBackground={colors.panel}
          onMouseDown={() => setActivePane("list")}
          style={horizontal
            ? { width: listLayout.paneWidth, flexShrink: 0, paddingTop: 1 }
            : { flexGrow: 1, paddingTop: 1 }}
        >
          {!loaded ? (
            loading ? <Loading label="Loading audit records" /> : <EmptyState title="Audit unavailable" detail="Press r to try again" />
          ) : entries.length === 0 ? (
            <EmptyState title="No matching audit records" detail="Adjust filters or wait for MCP activity" />
          ) : (
            <box
              onMouseScroll={(event) => handleSelectionScroll(
                event,
                (delta) => selectIndex((value) => clampIndex(value + delta, entries.length)),
              )}
              style={{ flexDirection: "column", flexGrow: 1 }}
            >
              <box style={{ height: 2, flexDirection: "row", paddingLeft: 1, paddingRight: 1 }}>
                <text fg={theme.faint} content="TIME       " />
                {!narrow && <text fg={theme.faint} content={`${"NODE".padEnd(listLayout.nodeWidth)} `} />}
                {!narrow && <text fg={theme.faint} content={`${"OPERATION".padEnd(listLayout.operationWidth)} `} />}
                <text fg={theme.faint} content="EVENT / TOOL" />
              </box>
              {rows.map((entry, offset) => {
                const index = start + offset
                const active = index === selected
                return (
                  <box
                    key={entry.id || `${entry.ts}-${entry.event}-${index}`}
                    onMouseDown={() => selectIndex(index)}
                    style={{
                      height: 1,
                      flexDirection: "row",
                      paddingLeft: 1,
                      paddingRight: 1,
                      backgroundColor: active ? colors.selected : index % 2 ? theme.panelAlt : undefined,
                    }}
                  >
                    <text fg={theme.faint} content={`${new Date(entry.ts * 1000).toLocaleTimeString().padEnd(11)} `} />
                    {!narrow && <text fg={active ? theme.text : theme.muted} content={`${fitAuditColumn(entry.node, listLayout.nodeWidth)} `} />}
                    {!narrow && <text fg={entryColor(entry)} content={`${fitAuditColumn(entry.operation, listLayout.operationWidth)} `} />}
                    <text
                      fg={active ? theme.text : theme.muted}
                      attributes={active ? 1 : 0}
                      content={fitAuditColumn(entry.tool || entry.event, listLayout.toolWidth)}
                    />
                  </box>
                )
              })}
            </box>
          )}
        </Panel>
        <Panel
          title="Call details"
          style={{
            ...(horizontal ? { flexGrow: 1, minWidth: 44 } : { width: "100%" }),
            height: detailHeight,
            padding: 1,
            gap: 1,
          }}
        >
          {detailError && detailError.id === current?.id ? (
            <EmptyState title="Call details unavailable" detail={detailError.message} />
          ) : displayed ? (
            <>
              <box style={{ height: 1, flexDirection: "row" }}>
                <text fg={colors.accent} attributes={1} content={displayed.tool || displayed.event} />
                <box style={{ flexGrow: 1 }} />
                <text fg={entryColor(displayed)} attributes={1} content={statusLabel(displayed)} />
              </box>
              <text
                fg={theme.faint}
                content={`${new Date(displayed.ts * 1000).toLocaleString()} · ${displayed.node}${duration ? ` · ${duration}` : ""}`}
              />
              <Panel
                title="Call result"
                active={activePane === "output"}
                accent={colors.accent}
                activeBackground={colors.panel}
                onMouseDown={() => setActivePane("output")}
                style={{ flexGrow: 1, minHeight: 0, overflow: "hidden", padding: 1 }}
              >
                <box
                  style={{
                    flexGrow: 1,
                    minWidth: 0,
                    minHeight: 0,
                    overflow: "hidden",
                    flexDirection: "column",
                  }}
                  onSizeChange={function (this: Renderable) {
                    const measurement = nextPreviewMeasurement(
                      measuredPreviewViewport.current,
                      previewViewport,
                      this.width,
                      this.height,
                    )
                    if (!measurement) return
                    measuredPreviewViewport.current = measurement.viewport
                    setPreviewBounds({
                      columns: Math.min(200, measurement.columns),
                      rows: Math.min(100, measurement.rows),
                    })
                  }}
                >
                  {displayed.image_preview?.kind === "image" ? (
                    <ImagePreviewView
                      preview={displayed.image_preview}
                      title={String(displayed.image_preview.path || "Image result")}
                    />
                  ) : (
                    <scrollbox
                      ref={outputScrollRef}
                      focused={false}
                      style={{ flexGrow: 1, minWidth: 0, minHeight: 0 }}
                      scrollY
                      verticalScrollbarOptions={{ visible: true }}
                    >
                      <HighlightedText content={outputText} baseColor={theme.muted} />
                    </scrollbox>
                  )}
                </box>
              </Panel>
              <Panel
                title="Call input"
                active={activePane === "input"}
                accent={colors.accent}
                activeBackground={colors.panel}
                onMouseDown={() => setActivePane("input")}
                style={{ flexGrow: 1, minHeight: 0, overflow: "hidden", padding: 1 }}
              >
                <scrollbox
                  ref={inputScrollRef}
                  focused={false}
                  style={{ flexGrow: 1, minWidth: 0, minHeight: 0 }}
                  scrollY
                  verticalScrollbarOptions={{ visible: true }}
                >
                  <HighlightedText content={inputText} baseColor={theme.faint} />
                </scrollbox>
              </Panel>
            </>
          ) : !loaded ? (
            loading ? <Loading label="Loading audit details" /> : <EmptyState title="Audit unavailable" detail="Press r to try again" />
          ) : (
            <EmptyState title="No record selected" detail="Use j/k to inspect entries" />
          )}
        </Panel>
      </box>
      <KeyHint
        accent={colors.accent}
        items={[
          { key: "Tab", label: "pane", onPress: () => cycleActivePane(1), disabled: footerLocked },
          { key: "j", label: activePane === "list" ? "down" : "scroll down", onPress: () => moveOrScroll({ name: "j" }), disabled: footerLocked || (activePane === "list" && entries.length === 0) },
          { key: "k", label: activePane === "list" ? "up" : "scroll up", onPress: () => moveOrScroll({ name: "k" }), disabled: footerLocked || (activePane === "list" && entries.length === 0) },
          { key: "n", label: "node", onPress: cycleNode, disabled: footerLocked },
          { key: "o", label: "operation", onPress: cycleOperation, disabled: footerLocked },
          { key: "t", label: "time", onPress: cycleTime, disabled: footerLocked },
          { key: "s", label: "sort", onPress: toggleSort, disabled: footerLocked },
          { key: "/", label: "search", onPress: () => setDialog({ type: "search" }), disabled: footerLocked },
          { key: "e", label: "event", onPress: () => setDialog({ type: "event" }), disabled: footerLocked },
          { key: "i", label: "session", onPress: () => setDialog({ type: "session" }), disabled: footerLocked },
          { key: "c", label: "clear", onPress: clearFilters, disabled: footerLocked },
          { key: "r", label: "refresh", onPress: () => void refresh(true), disabled: footerLocked || loading },
        ]}
      />
      {dialog.type !== "none" && (
        <Modal title={dialog.type === "search" ? "Search audit" : dialog.type === "event" ? "Filter event" : "Filter session"} height={7}>
          <text fg={theme.muted} content="Substring match; leave blank to clear" />
          <box style={{ height: 3, border: true, borderColor: theme.borderBright, paddingLeft: 1, paddingRight: 1 }}>
            <input
              focused
              value={dialog.type === "search" ? search : dialog.type === "event" ? event : session}
              onSubmit={applyDialog}
            />
          </box>
          <text fg={theme.faint} content="Enter apply · Esc cancel" />
        </Modal>
      )}
    </box>
  )
}
