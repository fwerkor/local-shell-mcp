import { act, render, screen, waitFor } from '@testing-library/react';
import Desktop from './Desktop';
import { workspaceSocket, type WorkspaceConnection } from './workspaceTransport';

type Listener = ((event: { data?: unknown; code?: number; reason?: string }) => void) | null;
type FakeSocket = {
  readyState: number;
  onopen: Listener;
  onmessage: Listener;
  onclose: Listener;
  sent: string[];
};

jest.mock('./workspaceTransport', () => {
  const sockets: FakeSocket[] = [];
  class Socket {
    readyState = 1;
    binaryType = 'blob';
    onopen: Listener = null;
    onmessage: Listener = null;
    onclose: Listener = null;
    sent: string[] = [];
    constructor() {
      sockets.push(this);
      queueMicrotask(() => this.onopen?.({}));
    }
    send(data: string) {
      this.sent.push(data);
    }
    close() {
      this.readyState = 3;
    }
  }
  return {
    workspaceSocket: () => new Socket(),
    __sockets: sockets,
  };
});
jest.mock('~/hooks/useLocalize', () => ({
  __esModule: true,
  default: () => (key: string) => key,
}));
jest.mock('~/hooks', () => ({ useAuthContext: () => ({ token: 'test' }) }));

const connection = { ui_path: '/api/ui', auth_mode: 'none' } as WorkspaceConnection;
const sockets = (workspaceSocket as unknown as { __sockets?: FakeSocket[] }).__sockets
  ?? ((jest.requireMock('./workspaceTransport') as { __sockets: FakeSocket[] }).__sockets);

beforeEach(() => {
  sockets.length = 0;
  Object.defineProperty(globalThis, 'createImageBitmap', {
    configurable: true,
    value: async () => ({ width: 8, height: 6, close() {} }),
  });
  Object.defineProperty(HTMLCanvasElement.prototype, 'getContext', {
    configurable: true,
    value: () => ({ drawImage() {} }),
  });
});

async function paintFrame(socket: FakeSocket) {
  await act(async () => {
    socket.onmessage?.({
      data: JSON.stringify({
        type: 'frame',
        observation_id: 'obs-1',
        bounds: { x: 0, y: 0, width: 8, height: 6 },
        ttl_s: 30,
        coordinate_input: true,
        image: true,
        frame_id: 1,
      }),
    });
    socket.onmessage?.({ data: new ArrayBuffer(4) });
  });
}

test('a dropped desktop connection keeps the last frame visible', async () => {
  render(<Desktop machine="local" windowId="win-1" connection={connection} />);
  await waitFor(() => expect(sockets).toHaveLength(1));
  const socket = sockets[0];
  await paintFrame(socket);
  const canvas = await screen.findByRole('img', { name: 'com_lsm_desktop_window_frame' });
  expect(canvas.className).not.toContain('hidden');

  await act(async () => {
    socket.onclose?.({ code: 1006, reason: '' });
  });

  expect(canvas.className).not.toContain('hidden');
  expect(screen.getAllByText(/com_lsm_workspace_disconnected/).length).toBeGreaterThan(0);
  expect(screen.queryByText('com_lsm_workspace_connecting')).not.toBeInTheDocument();
});
