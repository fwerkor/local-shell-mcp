import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import WorkspaceTerminal from './WorkspaceTerminal';
import type { WorkspaceConnection } from './workspaceTransport';

const mockWrite = jest.fn();
const mockRefetch = jest.fn();
let mockSessions = [
  { session_id: 'a', name: 'Shell A', cwd: '/a' },
  { session_id: 'b', name: 'Shell B', cwd: '/b' },
];
jest.mock('./hooks', () => ({
  useControllerQuery: () => ({ data: { sessions: mockSessions }, refetch: mockRefetch }),
}));
jest.mock('./api', () => ({ write: (...args: unknown[]) => mockWrite(...args) }));
jest.mock('~/hooks/useLocalize', () => ({
  __esModule: true,
  default: () => (key: string) => key,
}));
jest.mock('~/hooks', () => ({ useAuthContext: () => ({ token: 'test' }) }));
jest.mock('@librechat/client', () => ({
  ThemeContext: require('react').createContext({ resolvedMode: 'dark' }),
}));
jest.mock('@xterm/xterm', () => ({
  Terminal: jest.fn().mockImplementation(() => ({
    options: {}, open: jest.fn(), loadAddon: jest.fn(), dispose: jest.fn(),
    onData: () => ({ dispose: jest.fn() }),
  })),
}));
jest.mock('@xterm/addon-fit', () => ({ FitAddon: jest.fn() }));
jest.mock('./workspaceTransport', () => ({
  workspaceSocket: () => ({ close: jest.fn() }),
}));

const connection = { ui_path: '/api/ui', auth_mode: 'none' } as WorkspaceConnection;
const stop = () => screen.getByRole('button', { name: 'com_lsm_stop' });

beforeEach(() => {
  mockWrite.mockReset().mockResolvedValue({});
  mockRefetch.mockReset().mockResolvedValue({});
  mockSessions = [
    { session_id: 'a', name: 'Shell A', cwd: '/a' },
    { session_id: 'b', name: 'Shell B', cwd: '/b' },
  ];
  global.ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
});

test('switching shells cancels the previous stop confirmation', async () => {
  render(<WorkspaceTerminal machine="local" cwd="." connection={connection} />);
  fireEvent.click(stop());
  expect(screen.getByText('com_lsm_terminate_this_shell')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: /Shell B/ }));
  expect(screen.queryByText('com_lsm_terminate_this_shell')).not.toBeInTheDocument();
  fireEvent.click(stop());
  expect(mockWrite).not.toHaveBeenCalled();
  fireEvent.click(stop());
  await waitFor(() => expect(mockWrite).toHaveBeenCalledWith('terminals/kill', { machine: 'local', session_id: 'b' }));
});

test('automatic list refresh cannot retarget a stop confirmation', () => {
  const view = render(<WorkspaceTerminal machine="local" cwd="." connection={connection} />);
  fireEvent.click(stop());
  mockSessions = [mockSessions[1]];
  view.rerender(<WorkspaceTerminal machine="local" cwd="." connection={connection} />);
  expect(screen.queryByText('com_lsm_terminate_this_shell')).not.toBeInTheDocument();
  fireEvent.click(stop());
  expect(mockWrite).not.toHaveBeenCalled();
});
