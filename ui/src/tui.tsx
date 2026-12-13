import { createCliRenderer } from "@opentui/core"
import { createRoot, useKeyboard, useRenderer, useTerminalDimensions } from "@opentui/react"
import { useCallback, useEffect, useRef, useState } from "react"
import { api, formatError } from "./api"
import { AuditScreen } from "./audit-screen"
import { DashboardScreen } from "./dashboard-screen"
import { Modal, SCREENS, TopNav } from "./components"
import { FilesScreen } from "./files-screen"
import { appContentHeight, appContentWidth } from "./layout"
import { forceFullRepaint } from "./repaint"
import { RemotesScreen } from "./remotes-screen"
import { SessionsScreen } from "./sessions-screen"
import { TerminalsScreen } from "./terminals-screen"
import { theme } from "./theme"
import type { BootstrapPayload, Machine, ScreenName } from "./types"

function Help({ close }: { close: () => void }) {
  useKeyboard((key) => {
    if (key.name === "escape" || key.name === "f1" || key.name === "return") close()
  })
  return (
    <Modal title="Keyboard guide" width={82} height={22}>
      <text fg={theme.cyan} attributes={1} content="Global navigation" />
      <text fg={theme.muted} content="Alt+1…6  switch top-level screen (F2…F7 also work)" />
      <text fg={theme.muted} content="F9        refresh machine list" />
      <text fg={theme.muted} content="Alt+Q     quit the TUI" />
      <text fg={theme.muted} content="F1        show this guide" />
      <text fg={theme.borderBright} content="\nScreen conventions" />
      <text fg={theme.muted} content="Tab chooses a pane · j/k or arrows select rows or scroll the active pane" />
      <text fg={theme.muted} content="Enter activates · PgUp/PgDn/Home/End scroll read-only panes · Esc closes dialogs" />
      <text fg={theme.muted} content="[ / ] switches Files machines · Alt+[ / ] switches Terminal machines" />
      <text fg={theme.muted} content="Terminals: Alt+N new · Alt+W kill · PgUp/PgDn scroll · Alt+R refresh" />
      <text fg={theme.muted} content="Sessions: n new · f finish · c cancel · d delete · r refresh" />
      <text fg={theme.muted} content="The footer on every screen lists its contextual commands." />
      <text fg={theme.borderBright} content="\nAudit policy" />
      <text fg={theme.muted} content="Audit contains MCP-originated operations. Actions typed by a human in this TUI or the WebUI are intentionally excluded." />
      <box style={{ flexGrow: 1 }} />
      <text fg={theme.faint} content="Esc / Enter close" />
    </Modal>
  )
}

function StatusLine({
  status,
  bootstrap,
  width,
}: {
  status: string
  bootstrap: BootstrapPayload | null
  width: number
}) {
  const online = bootstrap?.machines.machines.filter((machine) => machine.status === "online").length || 0
  const narrow = width < 60
  const compact = width < 90
  const statusBudget = Math.max(8, width - (compact ? 14 : 30))
  const visibleStatus = status.length > statusBudget ? `${status.slice(0, Math.max(1, statusBudget - 1))}…` : status
  return (
    <box
      style={{
        height: 2,
        flexDirection: "row",
        alignItems: "center",
        paddingLeft: 1,
        paddingRight: 1,
        backgroundColor: theme.canvas,
      }}
    >
      <text fg={theme.green} content="● " />
      <text fg={theme.muted} content={`${online} online`} />
      <text fg={theme.faint} content={narrow ? "  " : "  │  "} />
      <text fg={theme.muted} content={visibleStatus} />
      <box style={{ flexGrow: 1 }} />
      {!compact && <text fg={theme.cyan} content="local-shell-mcp" />}
    </box>
  )
}

export function App() {
  const renderer = useRenderer()
  const { width, height } = useTerminalDimensions()
  const [screen, setScreen] = useState<ScreenName>("Dashboard")
  const [bootstrap, setBootstrap] = useState<BootstrapPayload | null>(null)
  const [machine, setMachine] = useState("local")
  const [status, setStatus] = useState("")
  const [connectionError, setConnectionError] = useState("")
  const [help, setHelp] = useState(false)
  const [terminalRawMode, setTerminalRawMode] = useState(false)
  const [interactionLocked, setInteractionLocked] = useState(false)
  const bootstrapRequest = useRef(0)

  const loadBootstrap = useCallback(async () => {
    const requestId = ++bootstrapRequest.current
    try {
      const payload = await api.bootstrap()
      if (requestId !== bootstrapRequest.current) return
      setBootstrap(payload)
      setMachine((current) =>
        payload.machines.machines.some((item) => item.name === current) ? current : "local",
      )
      setConnectionError("")
    } catch (error) {
      if (requestId === bootstrapRequest.current) {
        setConnectionError(`Connection failed: ${formatError(error)}`)
      }
    }
  }, [])

  useEffect(() => {
    void loadBootstrap()
    const timer = setInterval(() => void loadBootstrap(), 8_000)
    return () => {
      bootstrapRequest.current += 1
      clearInterval(timer)
    }
  }, [loadBootstrap])

  useEffect(() => {
    forceFullRepaint(renderer)
  }, [height, renderer, screen, width])

  useKeyboard((key) => {
    if (terminalRawMode) return
    if ((key.option || key.meta) && key.name === "q") {
      renderer.destroy()
      return
    }
    if (help || interactionLocked) return
    if (key.name === "f1") setHelp(true)
    else if ((key.option || key.meta) && /^[1-6]$/.test(key.name)) setScreen(SCREENS[Number(key.name) - 1]!)
    else if (/^f[2-7]$/.test(key.name)) setScreen(SCREENS[Number(key.name.slice(1)) - 2]!)
    else if (key.name === "f9") void loadBootstrap()
  })

  const machines: Machine[] = bootstrap?.machines.machines || [
    { name: "local", status: "online", capabilities: ["files", "terminals"] },
  ]
  const connectionStatus = bootstrap
    ? `Ready · ${bootstrap.machines.counts.total || bootstrap.machines.machines.length} machines`
    : "Connecting to local-shell-mcp…"
  const contentWidth = appContentWidth(width)
  const contentHeight = appContentHeight(height)

  let content
  if (screen === "Dashboard") {
    content = (
      <DashboardScreen
        width={contentWidth}
        height={contentHeight}
        setStatus={setStatus}
        keyboardEnabled={!help}
      />
    )
  } else if (screen === "Files") {
    content = (
      <FilesScreen
        machines={machines}
        machine={machine}
        onMachine={setMachine}
        width={contentWidth}
        height={contentHeight}
        setStatus={setStatus}
        keyboardEnabled={!help}
        onInteractionLockChange={setInteractionLocked}
      />
    )
  } else if (screen === "Terminals") {
    content = (
      <TerminalsScreen
        machines={machines}
        machine={machine}
        onMachine={setMachine}
        width={contentWidth}
        height={contentHeight}
        setStatus={setStatus}
        onRawModeChange={setTerminalRawMode}
        keyboardEnabled={!help}
        onInteractionLockChange={setInteractionLocked}
      />
    )
  } else if (screen === "Sessions") {
    content = (
      <SessionsScreen
        width={contentWidth}
        height={contentHeight}
        setStatus={setStatus}
        keyboardEnabled={!help}
        onInteractionLockChange={setInteractionLocked}
      />
    )
  } else if (screen === "Audit") {
    content = (
      <AuditScreen
        machines={machines}
        width={contentWidth}
        height={contentHeight}
        setStatus={setStatus}
        keyboardEnabled={!help}
        onInteractionLockChange={setInteractionLocked}
      />
    )
  } else {
    content = (
      <RemotesScreen
        width={contentWidth}
        height={contentHeight}
        setStatus={setStatus}
        keyboardEnabled={!help}
        onInteractionLockChange={setInteractionLocked}
      />
    )
  }

  return (
    <box style={{ width: "100%", height: "100%", flexDirection: "column", backgroundColor: theme.canvas, padding: 1 }}>
      <TopNav
        active={screen}
        width={contentWidth}
        version={String(bootstrap?.version.version || bootstrap?.version.package_version || "")}
        onSelect={(next) => {
          if (!terminalRawMode && !help && !interactionLocked) setScreen(next)
        }}
      />
      <box
        key={screen}
        style={{ flexGrow: 1, marginTop: 1, backgroundColor: theme.canvas }}
      >
        {content}
      </box>
      <StatusLine status={connectionError || status || connectionStatus} bootstrap={bootstrap} width={contentWidth} />
      {help && <Help close={() => setHelp(false)} />}
    </box>
  )
}

if (import.meta.main) {
  if (process.argv.includes("--version") || process.argv.includes("-V")) {
    console.log("local-shell-mcp OpenTUI")
    process.exit(0)
  }
  if (process.argv.includes("--help") || process.argv.includes("-h")) {
    console.log("Usage: local-shell-mcp-tui [--help] [--version]")
    process.exit(0)
  }

  const renderer = await createCliRenderer({
    exitOnCtrlC: false,
    targetFps: 30,
  })
  createRoot(renderer).render(<App />)
}
