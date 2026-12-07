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
