/** Inclusive range for one page of jobs. An empty page has no range. */
export function jobPageLabel(offset: number, count: number): string {
  if (count <= 0) return '—';
  const start = offset + 1;
  const end = offset + count;
  return start === end ? String(start) : `${start}–${end}`;
}

export function jobStatusClass(status: string): string {
  if (status === 'running' || status === 'starting' || status === 'stopping' || status === 'retrying') {
    return 'text-status-success';
  }
  if (status === 'failed' || status === 'lost' || status === 'error') return 'text-status-error';
  return 'text-text-secondary';
}
