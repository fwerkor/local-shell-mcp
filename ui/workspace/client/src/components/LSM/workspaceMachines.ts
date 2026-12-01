import type { MachineRow } from './api';

const machineName = (row: MachineRow) => String(row.machine || row.name || row.id || '');

export function workspaceMachineNames(rows: MachineRow[]): string[] {
  return [...new Set(rows.map(machineName).filter(Boolean))];
}

export function resolveWorkspaceMachine(rows: MachineRow[], selected: string): string {
  const names = workspaceMachineNames(rows);
  if (names.includes(selected)) return selected;
  const online = rows.find(
    (row) => machineName(row) && (row.status === 'online' || row.online === true),
  );
  return online ? machineName(online) : names[0] || '';
}
