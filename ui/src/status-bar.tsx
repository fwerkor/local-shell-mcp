import { truncateTerminalText } from "./terminal-output"
import { theme } from "./theme"

export function statusDotColor(status: string): string {
  const normalized = status.trim().toLowerCase()
  if (normalized.startsWith("connection failed")) return theme.red
  if (normalized.startsWith("connecting")) return theme.yellow
  return theme.green
}

export function StatusBar({
  status,
  online,
  width,
}: {
  status: string
  online: number
  width: number
}) {
  const count = `${online} online`
  const separator = width < 60 ? "  " : "  │  "
  const brand = width >= 90 ? "local-shell-mcp" : ""
  // Reserve both padding cells, the status dot and a gap before the brand.
  const fixedWidth = 2 + 2 + count.length + separator.length + (brand ? brand.length + 1 : 0)
  const visibleStatus = truncateTerminalText(status.replace(/[\r\n\t]+/g, " "), width - fixedWidth)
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
      <text fg={statusDotColor(status)} content="● " />
      <text fg={theme.muted} content={count} />
      <text fg={theme.faint} content={separator} />
      <text fg={theme.muted} content={visibleStatus} />
      <box style={{ flexGrow: 1 }} />
      {brand && <text fg={theme.cyan} content={brand} />}
    </box>
  )
}
