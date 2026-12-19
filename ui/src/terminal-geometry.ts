export const DEFAULT_TERMINAL_CELL_ASPECT = 2
const MIN_TERMINAL_CELL_ASPECT = 0.5
const MAX_TERMINAL_CELL_ASPECT = 5

function validCellAspect(value: number): number | null {
  if (!Number.isFinite(value)) return null
  if (value < MIN_TERMINAL_CELL_ASPECT || value > MAX_TERMINAL_CELL_ASPECT) return null
  return value
}

export function parseTerminalCellAspect(raw: string | undefined): number {
  return validCellAspect(Number(raw)) ?? DEFAULT_TERMINAL_CELL_ASPECT
}
