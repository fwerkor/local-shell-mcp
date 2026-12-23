import type { TConversation } from 'librechat-data-provider';
import { normalizeLocalConversationSelection } from './conversationSelection';

describe('normalizeLocalConversationSelection', () => {
  it('turns cleared ids into undefined so they override prior local state', () => {
    const normalized = normalizeLocalConversationSelection({
      endpoint: 'Opencode',
      model: 'deepseek-v4-pro',
      agent_id: null,
      assistant_id: null,
    } as unknown as Partial<TConversation>);
    expect(normalized.agent_id).toBeUndefined();
    expect(normalized.assistant_id).toBeUndefined();

    const previous = { agent_id: 'agent-1', assistant_id: 'assistant-1' } as TConversation;
    const merged = { ...previous, ...normalized };
    expect(merged.agent_id).toBeUndefined();
    expect(merged.assistant_id).toBeUndefined();
  });

  it('keeps selected ids intact', () => {
    const normalized = normalizeLocalConversationSelection({
      endpoint: 'agents',
      agent_id: 'agent-1',
      assistant_id: 'assistant-1',
    } as unknown as Partial<TConversation>);
    expect(normalized.agent_id).toBe('agent-1');
    expect(normalized.assistant_id).toBe('assistant-1');
  });
});
