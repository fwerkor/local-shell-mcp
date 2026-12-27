import type { Agents } from 'librechat-data-provider';

export const isPlanToolCall = (toolCall?: Agents.ToolCall): boolean =>
  toolCall?.name === 'plan_manage';
