import type { TConversation } from 'librechat-data-provider';

/**
 * Normalize a model/endpoint selection for local conversation state.
 *
 * The server accepts an explicit null `agent_id` / `assistant_id` to clear the
 * stored column or metadata. Local state has no such clearing convention: the
 * shared conversation schema treats an omitted/undefined id as cleared and
 * rejects null, so a null left in Recoil or the query cache breaks the next
 * payload build.
 */
export function normalizeLocalConversationSelection(
  selection: Partial<TConversation>,
): Partial<TConversation> {
  const normalized: Record<string, unknown> = { ...selection };
  if (normalized.agent_id === null) {
    normalized.agent_id = undefined;
  }
  if (normalized.assistant_id === null) {
    normalized.assistant_id = undefined;
  }
  return normalized as Partial<TConversation>;
}
