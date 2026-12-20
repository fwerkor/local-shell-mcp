import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import Operations from './Operations';

const mockRead = jest.fn();
const mockWrite = jest.fn();
jest.mock('./hooks', () => ({
  useControllerServices: () => ({ read: mockRead, write: mockWrite }),
}));
jest.mock('~/hooks/useLocalize', () => ({
  __esModule: true,
  default: () => (key: string) => key,
}));
jest.mock('./api', () => ({ asText: String }));

const first = { session_id: 'first', label: 'First', status: 'active', in_flight_calls: 0 };
const second = { session_id: 'second', label: 'Second', status: 'active', in_flight_calls: 1 };

beforeEach(() => {
  mockRead.mockReset();
  mockWrite.mockReset();
});

test('ignores a detail response from a previously selected session', async () => {
  let resolveFirst: (value: typeof first) => void = () => {};
  const firstDetail = new Promise<typeof first>(resolve => { resolveFirst = resolve; });
  mockRead.mockImplementation((path, params) =>
    Promise.resolve(path === 'logical-sessions' ? { sessions: [first, second] } :
      params.session_id === 'first' ? firstDetail : second),
  );
  render(<Operations section="sessions" />);
  fireEvent.click(await screen.findByText('First'));
  expect(screen.queryByText('com_lsm_finish')).not.toBeInTheDocument();
  fireEvent.click(screen.getByText('Second'));
  await screen.findByText(/"session_id": "second"/);
  await act(async () => { resolveFirst(first); });
  expect(screen.queryByText(/"session_id": "first"/)).not.toBeInTheDocument();
  expect(screen.queryByText('com_lsm_cancel')).not.toBeInTheDocument();
});

test('refreshes selected session detail after a successful lifecycle action', async () => {
  let current = first;
  mockRead.mockImplementation(path =>
    Promise.resolve(path === 'logical-sessions' ? { sessions: [current] } : current),
  );
  mockWrite.mockImplementation(async () => {
    current = { ...first, status: 'completed' };
    return current;
  });
  jest.spyOn(window, 'confirm').mockReturnValue(true);
  render(<Operations section="sessions" />);
  fireEvent.click(await screen.findByText('First'));
  fireEvent.click(await screen.findByText('com_lsm_finish'));
  await waitFor(() => expect(mockWrite).toHaveBeenCalledWith('logical-sessions/finish', { session_id: 'first' }));
  await screen.findByText(/"status": "completed"/);
  expect(screen.queryByText('com_lsm_finish')).not.toBeInTheDocument();
  expect(screen.queryByText('com_lsm_cancel')).not.toBeInTheDocument();
});

test('changing worker discards a rename draft instead of retargeting it', async () => {
  mockRead.mockResolvedValue({ machines: [
    { machine: 'worker-a', name: 'Worker A', status: 'online' },
    { machine: 'worker-b', name: 'Worker B', status: 'online' },
  ] });
  render(<Operations section="remotes" />);
  fireEvent.click(await screen.findByText('Worker A'));
  fireEvent.click(screen.getByRole('button', { name: 'com_lsm_rename' }));
  fireEvent.change(screen.getByRole('textbox', { name: 'com_lsm_rename_worker' }), {
    target: { value: 'New A' },
  });
  fireEvent.click(screen.getByRole('button', { name: /Worker B/ }));
  expect(screen.queryByRole('textbox', { name: 'com_lsm_rename_worker' })).not.toBeInTheDocument();
  expect(mockWrite).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: 'com_lsm_rename' }));
  expect(screen.getByRole('textbox', { name: 'com_lsm_rename_worker' })).toHaveValue('');
});

test('refresh keeps the current list visible until the next payload arrives', async () => {
  let resolveRefresh: (value: { sessions: typeof first[] }) => void = () => {};
  const refreshed = new Promise<{ sessions: typeof first[] }>(resolve => { resolveRefresh = resolve; });
  mockRead.mockImplementation(path =>
    path === 'logical-sessions' ? Promise.resolve({ sessions: [first] }) : Promise.resolve(first),
  );
  render(<Operations section="sessions" />);
  expect(await screen.findByText('First')).toBeInTheDocument();
  mockRead.mockImplementation(path =>
    path === 'logical-sessions' ? refreshed : Promise.resolve(first),
  );
  fireEvent.click(screen.getByRole('button', { name: 'com_lsm_refresh' }));
  expect(screen.getByText('First')).toBeInTheDocument();
  expect(screen.queryByText('com_lsm_loading')).not.toBeInTheDocument();
  await act(async () => { resolveRefresh({ sessions: [{ ...first, label: 'Updated' }] }); });
  expect(await screen.findByText('Updated')).toBeInTheDocument();
});
