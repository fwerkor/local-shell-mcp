import { activeTabAfterMachineChange, tabsAfterDeletedPath } from './workspaceTabs';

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

const fileTabs = [
  { id: 'keep', machine: 'local', kind: 'file', path: 'readme.txt' },
  { id: 'gone', machine: 'local', kind: 'file', path: 'hunt-delete.txt' },
  { id: 'nested', machine: 'local', kind: 'file', path: 'hunt-dir/nested.txt' },
  { id: 'remote', machine: 'remote-a', kind: 'file', path: 'hunt-delete.txt' },
  { id: 'desk', machine: 'local', kind: 'desktop' },
];

test('closes the deleted file tab and keeps the other open files', () => {
  expect(tabsAfterDeletedPath(fileTabs, 'gone', 'local', 'hunt-delete.txt', false)).toEqual({
    tabs: [fileTabs[0], fileTabs[2], fileTabs[3], fileTabs[4]],
    active: 'nested',
  });
});

test('closes file tabs inside a deleted directory', () => {
  expect(tabsAfterDeletedPath(fileTabs, 'nested', 'local', 'hunt-dir', true)).toEqual({
    tabs: [fileTabs[0], fileTabs[1], fileTabs[3], fileTabs[4]],
    active: 'remote',
  });
});

test('leaves tabs on another machine with the same path', () => {
  expect(tabsAfterDeletedPath(fileTabs, 'remote', 'local', 'hunt-delete.txt', false).tabs.map((tab) => tab.id)).toEqual([
    'keep',
    'nested',
    'remote',
    'desk',
  ]);
});
