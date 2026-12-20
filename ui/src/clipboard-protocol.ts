export const WEB_CLIPBOARD_OSC = 777

const WEB_CLIPBOARD_SET_PREFIX = "local-shell-mcp;clipboard;set;"
const WEB_CLIPBOARD_CLEAR_PAYLOAD = "local-shell-mcp;clipboard;clear"

export function webClipboardSequence(value: string): string {
  return `\u001b]${WEB_CLIPBOARD_OSC};${WEB_CLIPBOARD_SET_PREFIX}${encodeURIComponent(value)}\u0007`
}

export function webClipboardClearSequence(): string {
  return `\u001b]${WEB_CLIPBOARD_OSC};${WEB_CLIPBOARD_CLEAR_PAYLOAD}\u0007`
}
