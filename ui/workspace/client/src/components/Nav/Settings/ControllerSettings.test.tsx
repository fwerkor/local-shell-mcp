import { act, fireEvent, render, screen } from '@testing-library/react';
import ControllerSettings from './ControllerSettings';

const mockRead = jest.fn();
const mockWrite = jest.fn();

jest.mock('~/components/LSM/hooks', () => ({
  useControllerServices: () => ({ read: mockRead, write: mockWrite }),
}));
jest.mock('~/hooks/useLocalize', () => ({
  __esModule: true,
  default: () => (key: string) => key,
}));

const snapshot = {
  path: '/tmp/config.toml',
  revision: '1',
  running: { port: 8765, ui_path: '/ui' },
  fields: [],
};

beforeEach(() => {
  mockRead.mockReset();
  mockWrite.mockReset();
  jest.spyOn(window, 'confirm').mockReturnValue(true);
  jest.useFakeTimers();
});

afterEach(() => {
  jest.useRealTimers();
  jest.restoreAllMocks();
});

async function flush() {
  await act(async () => {
    await Promise.resolve();
  });
}

test('marks restart complete on the first successful poll after an outage', async () => {
  mockRead.mockResolvedValueOnce(snapshot);
  mockWrite.mockResolvedValue({});
  render(<ControllerSettings />);
  await flush();
  expect(await screen.findByText('/tmp/config.toml')).toBeInTheDocument();

  fireEvent.click(screen.getByRole('button', { name: 'com_lsm_settings_restart' }));
  await flush();

  mockRead.mockRejectedValueOnce(new Error('offline'));
  await act(async () => {
    jest.advanceTimersByTime(1400);
  });
  await flush();
  expect(screen.queryByText('com_lsm_settings_restart_done')).not.toBeInTheDocument();

  mockRead.mockResolvedValueOnce({ ...snapshot, revision: '2' });
  await act(async () => {
    jest.advanceTimersByTime(1400);
  });
  await flush();
  expect(screen.getByText('com_lsm_settings_restart_done')).toBeInTheDocument();
});
