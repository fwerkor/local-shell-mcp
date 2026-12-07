export type SessionAction = 'finish' | 'cancel';

export function sessionLifecycleActions(
  detail: { status?: unknown; plan?: unknown } | null | undefined,
): SessionAction[] {
  if (!detail || detail.status !== 'active') return [];
  const plan = detail.plan;
  const planStatus =
    plan && typeof plan === 'object' && 'status' in plan
      ? (plan as { status?: unknown }).status
      : undefined;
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
