type MachineTab = { id: string; machine: string };
type PathTab = MachineTab & { kind?: string; path?: string };

/** Keep the visible editor/desktop tab on the machine selected in the header. */
export function activeTabAfterMachineChange(
  tabs: MachineTab[],
  active: string,
  machine: string,
): string {
  const current = tabs.find((tab) => tab.id === active);
  if (current?.machine === machine) return active;
  for (let index = tabs.length - 1; index >= 0; index -= 1) {
    if (tabs[index].machine === machine) return tabs[index].id;
  }
  return '';
}

export function workspacePathWasDeleted(path: string, deletedPath: string, directory: boolean): boolean {
  if (path === deletedPath) return true;
  if (!directory) return false;
  const trimmed = deletedPath.replace(/[\\/]+$/, '');
  return path.startsWith(trimmed + '/') || path.startsWith(trimmed + '\\');
}

/** Drop file tabs for a deleted path, including files inside a deleted directory. */
export function tabsAfterDeletedPath<T extends PathTab>(
  tabs: T[],
  active: string,
  machine: string,
  deletedPath: string,
  directory: boolean,
): { tabs: T[]; active: string } {
  const next = tabs.filter((tab) => {
    if (tab.machine !== machine || tab.kind === 'desktop' || !tab.path) return true;
    return !workspacePathWasDeleted(tab.path, deletedPath, directory);
  });
  if (next.some((tab) => tab.id === active)) return { tabs: next, active };
  const closedIndex = tabs.findIndex((tab) => tab.id === active);
  const replacement = next[Math.min(Math.max(closedIndex, 0), next.length - 1)];
  return { tabs: next, active: replacement?.id ?? '' };
}
