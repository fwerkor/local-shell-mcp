import { act, render, waitFor } from '@testing-library/react';
import { Terminal } from '@xterm/xterm';
import WorkspaceTerminal from './WorkspaceTerminal';
import type { WorkspaceConnection } from './workspaceTransport';

type Listener = ((event?: { data?: unknown; code?: number }) => void) | null;

const mockReset = jest.fn();
const mockWrite = jest.fn();
const sockets: Array<{
  onopen: Listener;
  onmessage: Listener;
  onclose: Listener;
}> = [];

jest.mock('./hooks', () => ({
  useControllerQuery: () => ({
    data: { sessions: [{ session_id: 'a', name: 'Shell A', cwd: '/a' }] },
    refetch: jest.fn(),
  }),
}));
jest.mock('./api', () => ({ write: jest.fn() }));
jest.mock('~/hooks/useLocalize', () => ({
  __esModule: true,
  default: () => (key: string) => key,
}));
jest.mock('~/hooks', () => ({ useAuthContext: () => ({ token: 'test' }) }));
jest.mock('@librechat/client', () => ({
  ThemeContext: require('react').createContext({ resolvedMode: 'dark' }),
}), { virtual: true });
jest.mock('@xterm/xterm', () => ({
  Terminal: jest.fn().mockImplementation(() => ({
    options: {},
    cols: 80,
    rows: 24,
    open: jest.fn(),
    loadAddon: jest.fn(),
    dispose: jest.fn(),
    reset: mockReset,
    write: mockWrite,
    onData: () => ({ dispose: jest.fn() }),
  })),
}));
jest.mock('@xterm/addon-fit', () => ({
  FitAddon: jest.fn().mockImplementation(() => ({ fit: jest.fn() })),
}));
jest.mock('./workspaceTransport', () => ({
  workspaceSocket: () => {
    const socket = {
      readyState: 1,
      binaryType: 'blob',
      onopen: null as Listener,
      onmessage: null as Listener,
      onclose: null as Listener,
      send: jest.fn(),
      close: jest.fn(),
    };
    sockets.push(socket);
    return socket;
  },
}));

const connection = { ui_path: '/api/ui', auth_mode: 'none' } as WorkspaceConnection;

beforeEach(() => {
  sockets.length = 0;
  mockReset.mockReset();
  mockWrite.mockReset();
  (Terminal as unknown as jest.Mock).mockClear();
  global.ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
  Object.defineProperty(HTMLElement.prototype, 'clientWidth', { configurable: true, value: 400 });
  Object.defineProperty(HTMLElement.prototype, 'clientHeight', { configurable: true, value: 300 });
});

test('reopening a shell socket keeps the current terminal buffer', async () => {
  render(<WorkspaceTerminal machine="local" cwd="." connection={connection} />);
  await waitFor(() => expect(sockets).toHaveLength(1));
  await act(async () => {
    sockets[0].onopen?.();
  });
  expect(mockReset).not.toHaveBeenCalled();

  await act(async () => {
    sockets[0].onmessage?.({ data: 'previous output' });
    sockets[0].onclose?.({ code: 1006 });
  });
  await waitFor(() => expect(sockets).toHaveLength(2));
  await act(async () => {
    sockets[1].onopen?.();
  });
  expect(mockReset).not.toHaveBeenCalled();
  expect(mockWrite).toHaveBeenCalledWith('previous output');
});
