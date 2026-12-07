import type { TMessage } from 'librechat-data-provider';
import { isHeavyHistory } from './historyWindow';

const row = (message: Partial<TMessage>) => ({ message: message as TMessage });

describe('isHeavyHistory', () => {
  it('keeps ordinary short chats unvirtualized', () => {
    expect(isHeavyHistory(Array.from({ length: 25 }, () => row({ text: 'hello' })))).toBe(false);
  });

  it('virtualizes a short chat with many content parts', () => {
    const content = Array.from({ length: 101 }, () => ({ type: 'text', text: 'hello' }));
    expect(isHeavyHistory([row({ content } as Partial<TMessage>)])).toBe(true);
  });

  it('virtualizes large tool results even when the message has only one part', () => {
    const content = [{ type: 'tool_call', tool_call: { output: 'x'.repeat(300_000) } }];
    expect(isHeavyHistory([row({ content } as Partial<TMessage>)])).toBe(true);
  });

  it('virtualizes large plain text and compact history', () => {
    expect(isHeavyHistory([row({ text: 'x'.repeat(300_000) })])).toBe(true);
    expect(isHeavyHistory([row({ historyStub: true })])).toBe(true);
  });
});
