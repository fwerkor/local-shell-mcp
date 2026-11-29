import type { TMessage } from 'librechat-data-provider';
import { getMessageSenderLabel, resolveModelDisplayLabel } from './modelSender';

const message = (overrides: Partial<TMessage> = {}) =>
  ({
    sender: 'Model',
    model: 'deepseek-v4.1-flash',
    endpoint: 'custom-channel',
    ...overrides,
  }) as TMessage;

it('uses the selected model instead of the generic channel label', () => {
  expect(resolveModelDisplayLabel('Model', 'deepseek-v4.1-flash')).toBe('deepseek-v4.1-flash');
  expect(resolveModelDisplayLabel('Custom name', 'deepseek-v4.1-flash')).toBe('Custom name');
});

it('uses the historical message model rather than a generic sender', () => {
  expect(getMessageSenderLabel(message())).toBe('deepseek-v4.1-flash');
  expect(getMessageSenderLabel(message({ sender: 'Custom name' }))).toBe('Custom name');
  expect(getMessageSenderLabel(message({ model: undefined }))).toBe('Model');
});

it('preserves agent, assistant and user labels', () => {
  expect(getMessageSenderLabel(message(), 'agents')).toBe('Model');
  expect(getMessageSenderLabel(message({ endpoint: 'agents' }))).toBe('Model');
  expect(getMessageSenderLabel(message({ endpoint: 'assistants' }))).toBe('Model');
  expect(getMessageSenderLabel(message({ model: 'agent_private' }))).toBe('Model');
  expect(getMessageSenderLabel(message({ isCreatedByUser: true }))).toBe('Model');
});
