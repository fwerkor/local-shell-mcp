import type { Renderable, ScrollBoxRenderable, TextareaRenderable } from "@opentui/core"
import { useKeyboard } from "@opentui/react"
import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { api, formatError } from "./api"
import { EmptyState, KeyHint, Loading, MachineSidebar, Modal, Panel, formatBytes, useVisibleRows } from "./components"
import {
  highlightedRowIndex,
  fileListKey,
  isDoubleClick,
  pathBreadcrumbs,
  selectionIndexForPath,
  type PointerClick,
} from "./file-navigation"
import { calculateFilesLayout } from "./files-layout"
import { handleSelectionScroll } from "./mouse"
import { scrollPaneForKey } from "./pane-navigation"
import { clampIndex, nextPreviewMeasurement, payloadMatches } from "./state-utils"
import { HighlightedText } from "./syntax-highlight"
import { ImagePreviewView } from "./image-preview-view"
import { parseTerminalCellAspect } from "./terminal-geometry"
import { screenTheme, theme } from "./theme"
import type { FileEntry, FilePreview, FilesPayload, Machine } from "./types"

const colors = screenTheme.Files
const terminalCellAspect = parseTerminalCellAspect(process.env.LOCAL_SHELL_MCP_UI_CELL_ASPECT)

type Dialog =
  | { type: "none" }
  | {
      type: "input"
      action: "rename" | "new-file" | "new-dir"
      title: string
      value: string
      machine: string
      directory: string
      entry?: FileEntry
    }
  | { type: "confirm-delete"; machine: string; entry: FileEntry }
  | { type: "editor"; machine: string; entry: FileEntry; content: string; sha256: string }

interface ClipboardState {
  mode: "copy" | "move"
  machine: string
  entry: FileEntry
}

function icon(entry: FileEntry): string {
  if (entry.type === "link") return "↗"
  if (entry.type === "dir") return "▰"
  const lower = entry.name.toLowerCase()
  if (/\.(png|jpe?g|gif|webp|svg)$/.test(lower)) return "▧"
  if (/\.(zip|tar|gz|xz|7z)$/.test(lower)) return "◆"
  if (/\.(md|txt|rst|log)$/.test(lower)) return "≡"
  if (/\.(ts|tsx|js|jsx|py|rs|go|c|cpp|java|sh)$/.test(lower)) return "⌁"
  return "·"
}

function FileRows({
  entries,
  selected,
  height,
  onSelect,
  onScroll,
}: {
  entries: FileEntry[]
  selected: number
  height: number
  onSelect?: (entry: FileEntry, index: number) => void
  onScroll?: (delta: number) => void
}) {
  const { rows, start } = useVisibleRows(entries, selected, height)
  return (
    <box
      onMouseScroll={(event) => {
        if (onScroll) handleSelectionScroll(event, onScroll)
      }}
      style={{ flexDirection: "column", flexGrow: 1 }}
    >
      {rows.map((entry, offset) => {
        const index = start + offset
        const active = index === selected
        return (
          <box
            key={entry.path}
            onMouseUp={(event) => {
              if (event.button === 0) onSelect?.(entry, index)
            }}
            style={{
              height: 1,
              flexDirection: "row",
              paddingLeft: 1,
              paddingRight: 1,
              backgroundColor: active ? colors.selected : undefined,
            }}
          >
            <text fg={entry.type === "dir" ? colors.accent : theme.muted} content={`${icon(entry)} `} />
            <text
              fg={active ? theme.text : entry.hidden ? theme.faint : theme.muted}
              attributes={active ? 1 : 0}
              content={entry.name}
            />
            <box style={{ flexGrow: 1 }} />
            <text fg={theme.faint} content={entry.type === "dir" ? "dir" : formatBytes(entry.size)} />
          </box>
        )
      })}
    </box>
  )
}

type PreviewState = FilePreview | { kind: "error"; message: string } | null

function Preview({
  preview,
  entry,
  showHidden,
  onDirectoryEntrySelect,
  scrollRef,
}: {
  preview: PreviewState
  entry?: FileEntry
  showHidden: boolean
  onDirectoryEntrySelect?: (entry: FileEntry) => void
  scrollRef: { current: ScrollBoxRenderable | null }
}) {
  const directoryEntries = preview?.kind === "directory"
    ? (preview.entries || []).filter((item) => showHidden || !item.hidden)
    : []
  return (
    <box style={{ flexGrow: 1, minWidth: 0, minHeight: 0, overflow: "hidden", flexDirection: "column" }}>
      {!entry ? (
        <EmptyState title="No selection" detail="Choose an entry to inspect" />
      ) : !preview ? (
        <EmptyState title={entry.name} detail="Loading preview…" />
      ) : preview.kind === "error" ? (
        <EmptyState title="Preview unavailable" detail={preview.message} />
      ) : preview.kind === "directory" ? (
        <scrollbox
          ref={scrollRef}
          focused={false}
          style={{ flexGrow: 1, minWidth: 0, minHeight: 0, paddingLeft: 1, paddingRight: 1 }}
          scrollY
          verticalScrollbarOptions={{ visible: true }}
        >
          <text fg={colors.accent} attributes={1} content={entry.name} />
          <text fg={theme.faint} content={`${directoryEntries.length} visible entries`} />
          <text fg={theme.borderBright} content="" />
          {directoryEntries.slice(0, 30).map((item) => (
            <box
              key={item.path}
              onMouseUp={(event) => {
                if (event.button === 0) onDirectoryEntrySelect?.(item)
              }}
              style={{ height: 1, flexDirection: "row" }}
            >
              <text
                fg={item.type === "dir" ? colors.accent : theme.muted}
                content={`${icon(item)} ${item.name}`}
              />
            </box>
          ))}
        </scrollbox>
      ) : preview.kind === "image" ? (
        <ImagePreviewView preview={preview} title={entry.name} fallbackBytes={Number(entry.size || 0)} />
      ) : (
        <scrollbox
          ref={scrollRef}
          focused={false}
          style={{ flexGrow: 1, minWidth: 0, minHeight: 0, paddingLeft: 1, paddingRight: 1 }}
          scrollY
          verticalScrollbarOptions={{ visible: true }}
        >
          {preview.kind === "binary" ? (
            <text
              fg={theme.yellow}
              content={String(preview.content || preview.preview || "") || "Empty file"}
            />
          ) : (
            <HighlightedText
              content={String(preview.content || preview.preview || "") || "Empty file"}
              filename={entry.name}
            />
          )}
        </scrollbox>
      )}
    </box>
  )
}

export function FilesScreen({
  machines,
  machine,
  onMachine,
  width,
  height,
  setStatus,
  keyboardEnabled,
  onInteractionLockChange,
}: {
  machines: Machine[]
  machine: string
  onMachine: (machine: string) => void
  width: number
  height: number
  setStatus: (message: string) => void
  keyboardEnabled: boolean
  onInteractionLockChange: (locked: boolean) => void
}) {
  const [path, setPath] = useState(".")
  const [payload, setPayload] = useState<FilesPayload | null>(null)
  const [selected, setSelected] = useState(0)
  const [preview, setPreview] = useState<PreviewState>(null)
  const [showHidden, setShowHidden] = useState(false)
  const [dialog, setDialog] = useState<Dialog>({ type: "none" })
  const [clipboard, setClipboard] = useState<ClipboardState | null>(null)
  const [busy, setBusy] = useState(false)
  const [loadError, setLoadError] = useState<{ scope: string; message: string } | null>(null)
  const [narrowPane, setNarrowPane] = useState<"list" | "preview">("list")
  const [previewBounds, setPreviewBounds] = useState<{ columns: number; rows: number } | null>(null)
  const editorRef = useRef<TextareaRenderable>(null)
  const previewScrollRef = useRef<ScrollBoxRenderable | null>(null)
  const refreshRequest = useRef(0)
  const refreshController = useRef<AbortController | null>(null)
  const measuredPreviewViewport = useRef("")
  const lastCurrentClick = useRef<PointerClick | null>(null)
  const pendingSelection = useRef<{ machine: string; directory: string; target: string } | null>(null)
  const editorRequest = useRef(0)
  const machineRef = useRef(machine)
  machineRef.current = machine
  const activePayload = payloadMatches(payload, machine, path) ? payload : null
  function joinPath(parent: string, name: string): string {
    if (!parent || parent === ".") return name
    const trailingSeparator = activePayload?.windows_paths ? /[\\/]$/ : /\/$/
    return `${parent.replace(trailingSeparator, "")}/${name}`
  }

  const activeScope = `${machine}\u0000${path}`
  const activeError = loadError?.scope === activeScope ? loadError.message : null

  const entries = useMemo(
    () => (activePayload?.entries || []).filter((entry) => showHidden || !entry.hidden),
    [activePayload, showHidden],
  )
  const parentEntries = useMemo(
    () => (activePayload?.parent_entries || []).filter((entry) => showHidden || !entry.hidden),
    [activePayload, showHidden],
  )
  const current = entries[selected]
  const breadcrumbs = useMemo(() => pathBreadcrumbs(path), [path])
  const listHeight = Math.max(4, height - 10)

  const previousEntries = useRef(entries)
  useEffect(() => {
    const before = previousEntries.current
    previousEntries.current = entries
    setSelected((index) => {
      const prior = before[index]
      const match = prior && selectionIndexForPath(entries, prior.path)
      return match ?? clampIndex(index, entries.length)
    })
  }, [entries])

  useEffect(() => {
    const pending = pendingSelection.current
    if (
      !pending
      || pending.machine !== machine
      || pending.directory !== path
      || activePayload?.path !== path
    ) return
    pendingSelection.current = null
    const index = selectionIndexForPath(entries, pending.target)
    if (index !== null) setSelected(index)
  }, [activePayload?.path, entries, machine, path])

  const filesLayout = useMemo(() => calculateFilesLayout(width), [width])
  const { narrow, compact } = filesLayout
  const fallbackPreviewColumns = Math.max(
    8,
    narrow ? width - 8 : compact ? Math.floor(width * 0.45) - 6 : Math.floor(width * 0.4) - 8,
  )
  const previewColumns = previewBounds?.columns || fallbackPreviewColumns
  const previewRows = previewBounds?.rows || Math.max(4, listHeight - 3)
  const previewViewport = `${width}x${height}:${narrow ? narrowPane : "split"}`

  const refresh = useCallback(async () => {
    const requestId = ++refreshRequest.current
    const requestScope = `${machine}\u0000${path}`
    refreshController.current?.abort()
    const controller = new AbortController()
    refreshController.current = controller
    setBusy(true)
    setLoadError((current) => current?.scope === requestScope ? null : current)
    try {
      const next = await api.files(machine, path, controller.signal)
      if (requestId !== refreshRequest.current || controller.signal.aborted) return
      setPayload(next)
      setLoadError(null)
      setStatus(`${machine}:${path}`)
    } catch (error) {
      if (requestId === refreshRequest.current && !controller.signal.aborted) {
        const message = formatError(error)
        setLoadError({ scope: requestScope, message })
        setStatus(`Files: ${message}`)
      }
    } finally {
      if (requestId === refreshRequest.current) {
        refreshController.current = null
        setBusy(false)
      }
    }
  }, [machine, path, setStatus])

  useEffect(() => {
    pendingSelection.current = null
    setPayload(null)
    setPreview(null)
    setSelected(0)
    setDialog({ type: "none" })
    setClipboard(null)
    setNarrowPane("list")
  }, [machine])

  useEffect(() => {
    lastCurrentClick.current = null
  }, [machine, path])

  useEffect(() => {
    setSelected(0)
    void refresh()
    return () => {
      refreshRequest.current += 1
      refreshController.current?.abort()
      refreshController.current = null
    }
  }, [refresh])

  useEffect(() => {
    setPreview(null)
    previewScrollRef.current?.scrollTo(0)
  }, [current?.path, machine])

  useEffect(() => {
    const currentPath = current?.path
    if (!currentPath) return
    const controller = new AbortController()
    const timer = setTimeout(() => {
      void api
        .filePreview(
          machine,
          currentPath,
          previewColumns,
          previewRows,
          terminalCellAspect,
          controller.signal,
        )
        .then((result) => {
          if (!controller.signal.aborted) setPreview(result)
        })
        .catch((error) => {
          if (controller.signal.aborted) return
          const message = formatError(error)
          setPreview({ kind: "error", message })
          setStatus(`Preview: ${message}`)
        })
    }, 80)
    return () => {
      clearTimeout(timer)
      controller.abort()
    }
  }, [current, machine, previewColumns, previewRows, setStatus])

  useEffect(() => {
    onInteractionLockChange(dialog.type !== "none")
    return () => onInteractionLockChange(false)
  }, [dialog.type, onInteractionLockChange])

  const closeDialog = () => setDialog({ type: "none" })

  const performInputAction = async (value: string) => {
    const trimmed = value.trim()
    if (!trimmed || dialog.type !== "input") return
    if (dialog.machine !== machine) {
      closeDialog()
      return
    }
    try {
      if (dialog.action === "rename") {
        if (!dialog.entry) return
        const result = await api.fileAction<{ destination: string }>("rename", {
          machine: dialog.machine,
          path: dialog.entry.path,
          destination: joinPath(dialog.directory, trimmed),
        })
        pendingSelection.current = { machine: dialog.machine, directory: dialog.directory, target: result.destination }
      } else if (dialog.action === "new-file") {
        await api.fileAction("touch", {
          machine: dialog.machine,
          path: joinPath(dialog.directory, trimmed),
        })
      } else {
        await api.fileAction("mkdir", {
          machine: dialog.machine,
          path: joinPath(dialog.directory, trimmed),
        })
      }
      closeDialog()
      await refresh()
    } catch (error) {
      setStatus(`Files: ${formatError(error)}`)
    }
  }

  const openEditor = async (entry: FileEntry) => {
    if (entry.type === "dir") return
    const request = ++editorRequest.current
    const targetMachine = machine
    const isCurrent = () => editorRequest.current === request && machineRef.current === targetMachine
    setBusy(true)
    try {
      const content = await api.fileContent(targetMachine, entry.path)
      if (!isCurrent()) return
      if (!content.sha256) throw new Error("The editor did not receive a file revision")
      setDialog({
        type: "editor",
        machine: targetMachine,
        entry,
        content: String(content.content || ""),
        sha256: content.sha256,
      })
    } catch (error) {
      if (isCurrent()) setStatus(`Edit: ${formatError(error)}`)
    } finally {
      if (editorRequest.current === request) setBusy(false)
    }
  }

  const pasteClipboard = async () => {
    if (!clipboard) return
    if (clipboard.machine !== machine) {
      setStatus("Paste: clipboard belongs to another machine")
      return
    }
    const destination = joinPath(path, clipboard.entry.name)
    try {
      await api.fileAction(clipboard.mode === "copy" ? "copy" : "move", {
        machine,
        path: clipboard.entry.path,
        destination,
      })
      if (clipboard.mode === "move") setClipboard(null)
      await refresh()
    } catch (error) {
      setStatus(`Paste: ${formatError(error)}`)
    }
  }

  const switchMachine = (delta: number) => {
    if (!machines.length) return
    const index = Math.max(0, machines.findIndex((item) => item.name === machine))
    const next = (index + delta + machines.length) % machines.length
    if (machines[next]!.name === machine) return
    pendingSelection.current = null
    setPayload(null)
    setPreview(null)
    setDialog({ type: "none" })
    setClipboard(null)
    setPath(".")
    setNarrowPane("list")
    onMachine(machines[next]!.name)
  }

  const moveSelection = (delta: number) => {
    setSelected((value) => clampIndex(value + delta, entries.length))
  }
  const navigateTo = (nextPath: string, targetPath?: string) => {
    pendingSelection.current = targetPath
      ? { machine, directory: nextPath, target: targetPath }
      : null
    setPath(nextPath)
  }
  const goToParent = () => {
    if (activePayload) return navigateTo(activePayload.parent)
    // A failed or pending listing has no server-provided parent yet.
    const previous = payload?.machine === machine && payload.entries.some((entry) => entry.path === path)
      ? payload.path
      : undefined
    navigateTo(previous ?? breadcrumbs.at(-2)?.path ?? ".")
  }
  const activateEntry = (entry: FileEntry) => {
    if (entry.type === "dir") navigateTo(entry.path)
    else void openEditor(entry)
  }
  const activateCurrent = () => current && activateEntry(current)
  const selectCurrent = (entry: FileEntry, index: number) => {
    setSelected(index)
    const at = Date.now()
    if (isDoubleClick(lastCurrentClick.current, entry.path, at)) {
      lastCurrentClick.current = null
      activateEntry(entry)
      return
    }
    lastCurrentClick.current = { target: entry.path, at }
  }
  const selectPreviewEntry = (entry: FileEntry) => {
    if (!current || current.type !== "dir") return
    navigateTo(current.path, entry.path)
    if (narrow) setNarrowPane("list")
  }
  const toggleNarrowPane = () => setNarrowPane((value) => (value === "list" ? "preview" : "list"))
  const moveOrScroll = (key: { name: string; shift?: boolean }) => {
    if (narrowPane === "preview") return scrollPaneForKey(previewScrollRef.current, key)
    if (key.name === "j" || key.name === "down") {
      moveSelection(1)
      return true
    }
    if (key.name === "k" || key.name === "up") {
      moveSelection(-1)
      return true
    }
    return false
  }
  const createFile = () => setDialog({
    type: "input",
    action: "new-file",
    title: "New file",
    value: "",
    machine,
    directory: path,
  })
  const createDirectory = () => setDialog({
    type: "input",
    action: "new-dir",
    title: "New directory",
    value: "",
    machine,
    directory: path,
  })
  const renameCurrent = () => current && setDialog({
    type: "input",
    action: "rename",
    title: "Rename",
    value: current.name,
    machine,
    directory: path,
    entry: current,
  })
  const editCurrent = () => current && current.type !== "dir" && void openEditor(current)
  const copyCurrent = () => current && setClipboard({ mode: "copy", machine, entry: current })
  const moveCurrent = () => current && setClipboard({ mode: "move", machine, entry: current })
  const deleteCurrent = () => current && setDialog({ type: "confirm-delete", machine, entry: current })
  const footerLocked = !keyboardEnabled || dialog.type !== "none"

  useKeyboard((key) => {
    if (!keyboardEnabled) return
    if (dialog.type !== "none" && dialog.machine !== machine) {
      closeDialog()
      return
    }
    if (dialog.type === "editor") {
      if (key.name === "escape") closeDialog()
      if (key.ctrl && key.name === "s") {
        const content = editorRef.current?.plainText ?? dialog.content
        void api
          .fileAction("write", {
            machine: dialog.machine,
            path: dialog.entry.path,
            content,
            overwrite: true,
            expected_sha256: dialog.sha256,
          })
          .then(async () => {
            closeDialog()
            await refresh()
            setStatus(`Saved ${dialog.entry.name}`)
          })
          .catch((error) => {
            const detail = formatError(error)
            if (detail.includes("reload before saving")) {
              setStatus(`Save conflict: ${detail}`)
            } else {
              setStatus(`Save: ${detail}`)
            }
          })
      }
      return
    }
    if (dialog.type === "input") {
      if (key.name === "escape") closeDialog()
      return
    }
    if (dialog.type === "confirm-delete") {
      if (key.name === "escape" || key.name === "n") closeDialog()
      if (key.name === "y" || key.name === "return") {
        void api
          .fileAction("delete", {
            machine: dialog.machine,
            path: dialog.entry.path,
            recursive: dialog.entry.type === "dir",
          })
          .then(async () => {
            closeDialog()
            await refresh()
          })
          .catch((error) => setStatus(`Delete: ${formatError(error)}`))
      }
      return
    }

    if (key.name === "tab") {
      key.preventDefault()
      toggleNarrowPane()
      return
    }
    if (moveOrScroll(key)) return
    if (key.name === "g" && narrowPane === "list") {
      setSelected(key.shift ? Math.max(0, entries.length - 1) : 0)
    } else if (key.name === "h" || key.name === "left" || key.name === "backspace") goToParent()
    else if (key.name === "l" || key.name === "right" || key.name === "return") activateCurrent()
    else if (key.name === "." || key.name === "period") setShowHidden((value) => !value)
    else if (fileListKey(key, { directoryUnavailable: Boolean(activeError) }) === "refresh") void refresh()
    else if (fileListKey(key, { directoryUnavailable: Boolean(activeError) }) === "rename") renameCurrent()
    else if (key.name === "n" && key.shift) createDirectory()
    else if (key.name === "n") createFile()
    else if (key.name === "d") deleteCurrent()
    else if (key.name === "e") editCurrent()
    else if (key.name === "y") copyCurrent()
    else if (key.name === "x") moveCurrent()
    else if (key.name === "p") void pasteClipboard()
    else if (key.name === "[") switchMachine(-1)
    else if (key.name === "]") switchMachine(1)
  })

  return (
    <box style={{ flexGrow: 1, flexDirection: "column" }}>
      <box style={{ flexGrow: 1, flexDirection: "row", gap: 1 }}>
        {!compact && (
          <MachineSidebar
            machines={machines}
            selected={machine}
            accent={colors.accent}
            selectedColor={colors.selected}
            onSelect={(nextMachine) => {
              if (nextMachine === machine) return
              pendingSelection.current = null
              setPayload(null)
              setPreview(null)
              setDialog({ type: "none" })
              setClipboard(null)
              setPath(".")
              onMachine(nextMachine)
            }}
          />
        )}
        <box style={{ flexGrow: 1, flexDirection: "column" }}>
          <box style={{ height: 2, flexDirection: "row", alignItems: "center", paddingLeft: 1 }}>
            <text fg={theme.faint} content={`${machine}  `} />
            {breadcrumbs.map((crumb, index) => {
              const active = crumb.path === path
              return (
                <box key={crumb.path} style={{ flexDirection: "row" }}>
                  {index > 0 && <text fg={theme.faint} content=" / " />}
                  <text
                    onMouseUp={(event) => {
                      if (event.button === 0 && !active && dialog.type === "none") navigateTo(crumb.path)
                    }}
                    fg={active ? colors.accent : theme.muted}
                    attributes={active ? 1 : 0}
                    content={crumb.label}
                  />
                </box>
              )
            })}
            <box style={{ flexGrow: 1 }} />
            {busy && <text fg={theme.yellow} content="syncing  " />}
            {clipboard && (
              <text
                fg={clipboard.mode === "copy" ? theme.green : theme.orange}
                content={`${clipboard.mode}: ${clipboard.machine}:${clipboard.entry.path}  `}
              />
            )}
          </box>
          {narrow && (
            <box style={{ height: 2, flexDirection: "row", alignItems: "center", paddingLeft: 1 }}>
              {(["list", "preview"] as const).map((pane) => {
                const active = narrowPane === pane
                return (
                  <box
                    key={pane}
                    onMouseDown={() => setNarrowPane(pane)}
                    style={{
                      height: 1,
                      marginRight: 1,
                      paddingLeft: 1,
                      paddingRight: 1,
                      backgroundColor: active ? colors.selected : theme.panelAlt,
                    }}
                  >
                    <text fg={active ? colors.accent : theme.muted} attributes={active ? 1 : 0} content={pane === "list" ? "LIST" : "PREVIEW"} />
                  </box>
                )
              })}
              <box style={{ flexGrow: 1 }} />
              <text fg={theme.faint} content="Tab switch  " />
            </box>
          )}
          <box style={{ flexGrow: 1, flexDirection: "row", gap: 1 }}>
            {!compact && (
              <Panel
                title="Parent"
                style={{
                  width: filesLayout.parentWidth,
                  flexGrow: 0,
                  flexShrink: 0,
                  overflow: "hidden",
                  paddingTop: 1,
                }}
              >
                {!activePayload ? (
                  activeError ? <EmptyState title="Directory unavailable" detail="Press r to try again" /> : <Loading label="Loading parent directory" />
                ) : (
                  <FileRows
                    entries={parentEntries}
                    selected={highlightedRowIndex(parentEntries, path)}
                    height={listHeight}
                    onSelect={(entry) => {
                      if (entry.type === "dir") navigateTo(entry.path)
                    }}
                  />
                )}
              </Panel>
            )}
            {(!narrow || narrowPane === "list") && (
              <Panel
                title="Current"
                active={narrowPane === "list"}
                accent={colors.accent}
                activeBackground={colors.panel}
                onMouseDown={() => setNarrowPane("list")}
                style={{
                  width: filesLayout.currentWidth,
                  flexGrow: 0,
                  flexShrink: 0,
                  overflow: "hidden",
                  paddingTop: 1,
                }}
              >
                {!activePayload ? (
                  activeError ? <EmptyState title="Directory unavailable" detail="Press r to try again" /> : <Loading label="Loading directory" />
                ) : entries.length ? (
                  <FileRows
                    entries={entries}
                    selected={selected}
                    height={listHeight}
                    onSelect={selectCurrent}
                    onScroll={(delta) => setSelected((value) => clampIndex(value + delta, entries.length))}
                  />
                ) : (
                  <EmptyState title="Empty directory" detail="n file · N directory" />
                )}
              </Panel>
            )}
            {(!narrow || narrowPane === "preview") && (
              <Panel
                title="Preview"
                active={narrowPane === "preview"}
                accent={colors.accent}
                activeBackground={colors.panel}
                onMouseDown={() => setNarrowPane("preview")}
                style={{
                  width: filesLayout.previewWidth,
                  flexGrow: 0,
                  flexShrink: 0,
                  overflow: "hidden",
                  paddingTop: 1,
                }}
              >
                <box style={{ height: 1, flexShrink: 0, minWidth: 0, overflow: "hidden", paddingLeft: 1, paddingRight: 1 }}>
                  <text
                    fg={current ? colors.accent : theme.faint}
                    attributes={current ? 1 : 0}
                    content={current ? `Selected · ${current.name}` : "No selection"}
                  />
                </box>
                <box
                  style={{ flexGrow: 1, minWidth: 0, minHeight: 0, overflow: "hidden", flexDirection: "column" }}
                  onSizeChange={function (this: Renderable) {
                    const measurement = nextPreviewMeasurement(
                      measuredPreviewViewport.current,
                      previewViewport,
                      this.width,
                      this.height,
                    )
                    if (!measurement) return
                    measuredPreviewViewport.current = measurement.viewport
                    setPreviewBounds({ columns: measurement.columns, rows: measurement.rows })
                  }}
                >
                  {!activePayload ? (
                    activeError ? <EmptyState title="Preview unavailable" detail="The directory could not be loaded" /> : <Loading label="Loading preview" />
                  ) : (
                    <Preview
                      preview={preview}
                      entry={current}
                      showHidden={showHidden}
                      onDirectoryEntrySelect={selectPreviewEntry}
                      scrollRef={previewScrollRef}
                    />
                  )}
                </box>
              </Panel>
            )}
          </box>
        </box>
      </box>
      <KeyHint
        accent={colors.accent}
        items={[
          { key: "Tab", label: "pane", onPress: toggleNarrowPane, disabled: footerLocked },
          { key: "j", label: narrowPane === "preview" ? "scroll down" : "down", onPress: () => moveOrScroll({ name: "j" }), disabled: footerLocked || (narrowPane === "list" && entries.length === 0) },
          { key: "k", label: narrowPane === "preview" ? "scroll up" : "up", onPress: () => moveOrScroll({ name: "k" }), disabled: footerLocked || (narrowPane === "list" && entries.length === 0) },
          { key: "h", label: "parent", onPress: goToParent, disabled: footerLocked },
          { key: "l", label: "open", onPress: activateCurrent, disabled: footerLocked || !current },
          { key: "n", label: "new file", onPress: createFile, disabled: footerLocked },
          { key: "N", label: "new dir", onPress: createDirectory, disabled: footerLocked },
          { key: "r", label: "rename", onPress: renameCurrent, disabled: footerLocked || !current || Boolean(activeError) },
          { key: "R", label: "refresh", onPress: () => void refresh(), disabled: footerLocked },
          { key: "e", label: "edit", onPress: editCurrent, disabled: footerLocked || !current || current.type === "dir" },
          { key: "y", label: "copy", onPress: copyCurrent, disabled: footerLocked || !current },
          { key: "x", label: "move", onPress: moveCurrent, disabled: footerLocked || !current },
          { key: "p", label: "paste", onPress: () => void pasteClipboard(), disabled: footerLocked || !clipboard },
          { key: "d", label: "delete", onPress: deleteCurrent, disabled: footerLocked || !current },
          { key: ".", label: "hidden", onPress: () => setShowHidden((value) => !value), disabled: footerLocked },
        ]}
      />
      {dialog.type === "input" && (
        <Modal title={dialog.title} height={7}>
          <text fg={theme.muted} content={dialog.action === "rename" ? "Enter the new name" : "Enter a name"} />
          <box style={{ height: 3, border: true, borderColor: theme.borderBright, paddingLeft: 1, paddingRight: 1 }}>
            <input focused value={dialog.value} onSubmit={(value: unknown) => void performInputAction(typeof value === "string" ? value : "")} />
          </box>
          <text fg={theme.faint} content="Enter confirm · Esc cancel" />
        </Modal>
      )}
      {dialog.type === "confirm-delete" && (
        <Modal title="Delete" height={7}>
          <text fg={theme.red} attributes={1} content={`Delete ${dialog.entry.name}?`} />
          <text fg={theme.muted} content={dialog.entry.type === "dir" ? "This recursively removes the directory." : "This removes the file."} />
          <text fg={theme.faint} content="y / Enter confirm · n / Esc cancel" />
        </Modal>
      )}
      {dialog.type === "editor" && (
        <Modal
          title={`Edit · ${dialog.entry.name}`}
          width={Math.max(38, Math.min(120, width - 6))}
          height={Math.max(12, height - 6)}
        >
          <textarea
            ref={editorRef}
            focused
            initialValue={dialog.content}
            style={{ flexGrow: 1, backgroundColor: theme.bg, textColor: theme.text }}
          />
          <text fg={theme.faint} content="Ctrl+S save · Esc / Ctrl+[ cancel" />
        </Modal>
      )}
    </box>
  )
}
