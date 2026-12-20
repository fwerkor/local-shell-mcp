import { activeTabAfterMachineChange } from './workspaceTabs';

const tabs = [
  { id: 'file-a', machine: 'local' },
  { id: 'file-b', machine: 'remote-a' },
  { id: 'desk-b', machine: 'remote-a' },
];

test('keeps the active tab when it already belongs to the selected machine', () => {
  expect(activeTabAfterMachineChange(tabs, 'file-b', 'remote-a')).toBe('file-b');
});

test('switches to the newest tab for the newly selected machine', () => {
  expect(activeTabAfterMachineChange(tabs, 'file-a', 'remote-a')).toBe('desk-b');
});

test('clears the active tab when the selected machine has none', () => {
  expect(activeTabAfterMachineChange(tabs, 'file-a', 'remote-b')).toBe('');
});
