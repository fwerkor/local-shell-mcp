import { createCliRenderer } from "@opentui/core"
import { createRoot, useKeyboard, useRenderer, useTerminalDimensions } from "@opentui/react"
import { useEffect, useState } from "react"
import { useTuiBootstrap } from "./use-tui-bootstrap"
import { AuditScreen } from "./audit-screen"
import { DashboardScreen } from "./dashboard-screen"
import { SCREENS, TopNav } from "./components"
import { FilesScreen } from "./files-screen"
import { Help } from "./help"
import { appContentHeight, appContentWidth } from "./layout"
import { forceFullRepaint } from "./repaint"
import { RemotesScreen } from "./remotes-screen"
import { SessionsScreen } from "./sessions-screen"
import { StatusBar } from "./status-bar"
import { TerminalsScreen } from "./terminals-screen"
import { theme } from "./theme"
import type { BootstrapPayload, Machine, ScreenName } from "./types"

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
  return <StatusBar status={status} online={online} width={width} />
}

function App() {
  const renderer = useRenderer()
  const { width, height } = useTerminalDimensions()
  const [screen, setScreen] = useState<ScreenName>("Dashboard")
  const { bootstrap, machine, setMachine, loadBootstrap, status, setStatus } = useTuiBootstrap()
  const [help, setHelp] = useState(false)
  const [terminalRawMode, setTerminalRawMode] = useState(false)
  const [interactionLocked, setInteractionLocked] = useState(false)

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
        machine={machine}
        onMachine={setMachine}
        onMachinesChanged={loadBootstrap}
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
      <StatusLine status={status} bootstrap={bootstrap} width={contentWidth} />
      {help && <Help close={() => setHelp(false)} />}
    </box>
  )
}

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
