export type OperationSummary = { status: string; title: string; note: string };

function text(value: unknown): string {
  return typeof value === 'string' || typeof value === 'number' ? String(value) : '';
}

/** Fields worth reading before the raw JSON detail payload. */
export function operationSummary(detail: object | null | undefined): OperationSummary | null {
  if (!detail) return null;
  const row = detail as Record<string, unknown>;
  const progress = row.progress;
  const fromProgress = progress && typeof progress === 'object' && !Array.isArray(progress)
    ? text((progress as Record<string, unknown>).summary)
    : '';
  const summary: OperationSummary = {
    status: text(row.status || row.severity),
    title: text(row.objective || row.label),
    note: fromProgress || text(row.operation),
  };
  if (!summary.status && !summary.title && !summary.note) return null;
  return summary;
}

export function operationStatusClass(status: string): string {
  const value = status.toLowerCase();
  if (value === 'active' || value === 'running' || value === 'starting' || value === 'online' || value === 'connected' || value === 'retrying') {
    return 'border-status-success-border bg-status-success-subtle text-status-success';
  }
  if (value === 'offline' || value === 'blocked' || value === 'stopping') {
    return 'border-status-warning-border bg-status-warning-subtle text-status-warning';
  }
  if (value === 'failed' || value === 'error' || value === 'lost' || value === 'revoked' || value === 'cancelled' || value === 'canceled') {
    return 'border-status-error-border bg-status-error-subtle text-status-error';
  }
  return 'border-border-light bg-surface-secondary text-text-secondary';
}
