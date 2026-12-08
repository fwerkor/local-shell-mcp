/** A single path segment. Rejects empty names and anything that would escape the directory. */
export function workspaceEntryName(name: string): string | null {
  const trimmed = name.trim();
  if (!trimmed || trimmed === '.' || trimmed === '..' || /[\\/]/.test(trimmed)) return null;
  return trimmed;
}
