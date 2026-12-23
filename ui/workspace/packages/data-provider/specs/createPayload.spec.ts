import createPayload from '../src/createPayload';
import { tConvoUpdateSchema } from '../src/schemas';
import type { TSubmission } from '../src/types';

function submissionWithConversation(conversation: TSubmission['conversation']): TSubmission {
  return {
    conversation,
    endpointOption: { endpoint: 'Opencode', endpointType: 'openAI' },
    userMessage: { messageId: 'user-message' },
  } as unknown as TSubmission;
}

describe('createPayload conversation schema', () => {
  it('accepts stored null agent and assistant ids and omits them', () => {
    const conversation = {
      conversationId: 'conversation-1',
      endpoint: 'Opencode',
      model: 'model-1',
      agent_id: null,
      assistant_id: null,
    };

    const parsed = tConvoUpdateSchema.parse(conversation);
    expect(parsed.agent_id).toBeUndefined();
    expect(parsed.assistant_id).toBeUndefined();

    const { payload } = createPayload(submissionWithConversation(conversation));
    expect(payload.conversationId).toBe('conversation-1');
  });

  it('keeps real agent and assistant ids intact', () => {
    const parsed = tConvoUpdateSchema.parse({
      conversationId: 'conversation-1',
      endpoint: 'agents',
      agent_id: 'agent-1',
      assistant_id: 'assistant-1',
    });
    expect(parsed.agent_id).toBe('agent-1');
    expect(parsed.assistant_id).toBe('assistant-1');
  });
});
