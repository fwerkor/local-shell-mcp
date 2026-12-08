import { terminalMinimumContrast, terminalTheme } from './terminalTheme';

describe('workspace terminal theme', () => {
  test('uses a light surface when the app is not in dark mode', () => {
    expect(terminalTheme(false).background).toBe('#fafafa');
    expect(terminalTheme(true).background).toBe('#171717');
  });

  test('uses contrasting text inside block cursors', () => {
    for (const dark of [false, true]) {
      const theme = terminalTheme(dark);
      expect(theme.cursorAccent).toBe(theme.background);
      expect(theme.cursorAccent).not.toBe(theme.cursor);
    }
  });

  test('adjusts ANSI foreground contrast in light mode without changing dark mode', () => {
    expect(terminalMinimumContrast(false)).toBe(4.5);
    expect(terminalMinimumContrast(true)).toBe(1);
  });
});
