import type { ScrollBoxRenderable } from "@opentui/core"
import { useKeyboard } from "@opentui/react"
import { useRef } from "react"
import { Modal } from "./components"
import { theme } from "./theme"

export function Help({ close }: { close: () => void }) {
  const scrollRef = useRef<ScrollBoxRenderable | null>(null)
  useKeyboard((key) => {
    if (key.name === "escape" || key.name === "f1" || key.name === "return") {
      close()
      return
    }
    const box = scrollRef.current
    if (!box) return
    if (key.name === "j" || key.name === "down") box.scrollBy(1)
    else if (key.name === "k" || key.name === "up") box.scrollBy(-1)
    else if (key.name === "pagedown") box.scrollBy(6)
    else if (key.name === "pageup") box.scrollBy(-6)
    else if (key.name === "home") box.scrollTo(0)
    else if (key.name === "end") box.scrollTo(box.scrollHeight)
  })
  return (
    <Modal title="Keyboard guide" width={82} height={22}>
      <scrollbox
        ref={scrollRef}
        focused={false}
        scrollY
        verticalScrollbarOptions={{ visible: true }}
        style={{ flexGrow: 1 }}
      >
        <text fg={theme.cyan} attributes={1} content="Global navigation" />
        <text fg={theme.muted} content="Alt+1…6  switch top-level screen (F2…F7 also work)" />
        <text fg={theme.muted} content="F9        refresh machine list" />
        <text fg={theme.muted} content="Alt+Q     quit the TUI" />
        <text fg={theme.muted} content="F1        show this guide" />
        <text fg={theme.borderBright} content="\nScreen conventions" />
        <text fg={theme.muted} content="Tab chooses a pane · j/k or arrows select rows or scroll the active pane" />
        <text fg={theme.muted} content="Enter activates · PgUp/PgDn/Home/End scroll read-only panes · Esc closes dialogs" />
        <text fg={theme.muted} content="[ / ] switches Files machines · Alt+[ / ] switches Terminal machines" />
        <text fg={theme.muted} content="Files: h parent · l open · n/N new · r rename · R refresh · e edit · . hidden" />
        <text fg={theme.muted} content="Terminals: Alt+N new · Alt+W kill · PgUp/PgDn scroll · Alt+R refresh" />
        <text fg={theme.muted} content="Sessions: n new · f finish · c cancel · d delete · r refresh" />
        <text fg={theme.muted} content="Remotes: n invite · e rename · x reset queue · d revoke · r refresh" />
        <text fg={theme.muted} content="The footer on every screen lists its contextual commands." />
        <text fg={theme.borderBright} content="\nAudit policy" />
        <text fg={theme.muted} content="Audit contains MCP-originated operations. Actions typed by a human in this TUI or the WebUI are intentionally excluded." />
      </scrollbox>
      <text fg={theme.faint} content="Esc / Enter close · j/k scroll" />
    </Modal>
  )
}
