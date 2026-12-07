import { describe, expect, test } from 'bun:test';
import { workspaceEntryName } from './workspaceEntryName';

describe('workspace entry names', () => {
  test('keeps a normal file or folder name', () => {
    expect(workspaceEntryName(' notes.txt ')).toBe('notes.txt');
    expect(workspaceEntryName('src')).toBe('src');
  });

  test('rejects names that are empty or walk out of the directory', () => {
    expect(workspaceEntryName('   ')).toBeNull();
    expect(workspaceEntryName('.')).toBeNull();
    expect(workspaceEntryName('..')).toBeNull();
    expect(workspaceEntryName('a/b')).toBeNull();
    expect(workspaceEntryName('a\\b')).toBeNull();
  });
});
