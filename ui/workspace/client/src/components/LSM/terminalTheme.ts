export type TerminalColors = {
  background: string;
  foreground: string;
  cursor: string;
  selectionBackground: string;
};

/** xterm colors for the workspace shell. Light mode follows the app instead of staying black. */
export function terminalTheme(dark: boolean): TerminalColors {
  return dark
    ? { background: '#171717', foreground: '#e5e5e5', cursor: '#e5e5e5', selectionBackground: '#404040' }
    : { background: '#fafafa', foreground: '#171717', cursor: '#171717', selectionBackground: '#d4d4d4' };
}
