import { isAgentsEndpoint, isAssistantsEndpoint } from 'librechat-data-provider';
import type { TMessage } from 'librechat-data-provider';

/** The LSM channel label is a placeholder, not a user-configured display name. */
export function resolveModelDisplayLabel(label?: string | null, model?: string | null) {
  return label === 'Model' ? model || undefined : label;
}

/** Use the model recorded on the message, never the conversation's current model. */
export function getMessageSenderLabel(message?: TMessage, conversationEndpoint?: string | null) {
  const sender = message?.sender;
  if (
    message?.isCreatedByUser ||
    isAgentsEndpoint(message?.endpoint) ||
    isAssistantsEndpoint(message?.endpoint) ||
    isAgentsEndpoint(conversationEndpoint) ||
    isAssistantsEndpoint(conversationEndpoint)
  ) {
    return sender;
  }
  const model = message?.model;
  if (sender === 'Model' && model && !model.startsWith('agent_') && !model.startsWith('asst_')) {
    return model;
  }
  return sender;
}
