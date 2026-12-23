import type { TMessage } from 'librechat-data-provider';
import { isHeavyHistory, needsExpansion } from './historyWindow';

const row = (message: Partial<TMessage>) => ({ message: message as TMessage });

describe('isHeavyHistory', () => {
  it('keeps ordinary short chats unvirtualized', () => {
    expect(isHeavyHistory(Array.from({ length: 25 }, () => row({ text: 'hello' })))).toBe(false);
  });

  it('tolerates sparse streaming content before earlier steps arrive', () => {
    const content = new Array(3);
    content[1] = null;
    content[2] = { type: 'tool_call', tool_call: { output: 'small' } };
    expect(isHeavyHistory([row({ content })])).toBe(false);
    content[2].tool_call.output = 'x'.repeat(300_000);
    expect(isHeavyHistory([row({ content })])).toBe(true);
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

it('does not auto-hydrate oversized previews', () => {
  const body = { ...row({ historyStub: true }).message, historyOversized: true };
  expect(needsExpansion(body)).toBe(true);
  expect(needsExpansion({ ...body, historyStub: false })).toBe(false);
  expect(needsExpansion(row({ historyStub: true }).message)).toBe(false);
});
