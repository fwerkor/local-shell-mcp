export type TerminalColors = {
  background: string;
  foreground: string;
  cursor: string;
  cursorAccent: string;
  selectionBackground: string;
};

/** xterm colors for the workspace shell. Light mode follows the app instead of staying black. */
export function terminalTheme(dark: boolean): TerminalColors {
  return dark
    ? { background: '#171717', foreground: '#e5e5e5', cursor: '#e5e5e5', cursorAccent: '#171717', selectionBackground: '#404040' }
    : { background: '#fafafa', foreground: '#171717', cursor: '#171717', cursorAccent: '#fafafa', selectionBackground: '#d4d4d4' };
}

/** In light mode, also adapt ANSI and extended color foregrounds for readability. */
export function terminalMinimumContrast(dark: boolean): number {
  return dark ? 1 : 4.5;
}
