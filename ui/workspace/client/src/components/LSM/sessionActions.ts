export type SessionAction = 'finish' | 'cancel';

export function sessionLifecycleActions(
  detail: { status?: unknown; plan?: unknown; in_flight_calls?: unknown } | null | undefined,
): SessionAction[] {
  if (!detail || detail.status !== 'active') return [];
  const plan = detail.plan;
  if (typeof detail.in_flight_calls === 'number' && detail.in_flight_calls > 0) return [];
  const planStatus =
    plan && typeof plan === 'object' && 'status' in plan
      ? (plan as { status?: unknown }).status
      : undefined;
  if (plan && typeof plan === 'object' && 'in_flight_calls' in plan &&
      typeof plan.in_flight_calls === 'number' && plan.in_flight_calls > 0) return [];
  const actions: SessionAction[] = [];
  if (planStatus !== 'active' && planStatus !== 'blocked') actions.push('finish');
  actions.push('cancel');
  return actions;
}

export function sessionActionConfirm(
  action: SessionAction,
  finishLabel: string,
  cancelLabel: string,
  sessionLabel: string,
): string {
  return `${action === 'finish' ? finishLabel : cancelLabel} ${sessionLabel}`;
}
