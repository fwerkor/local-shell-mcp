type MachineTab = { id: string; machine: string };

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
