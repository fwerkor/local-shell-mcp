import { describe, expect, test } from 'bun:test';
import { terminalTheme } from './terminalTheme';

describe('workspace terminal theme', () => {
  test('uses a light surface when the app is not in dark mode', () => {
    expect(terminalTheme(false).background).toBe('#fafafa');
    expect(terminalTheme(true).background).toBe('#171717');
  });
});
