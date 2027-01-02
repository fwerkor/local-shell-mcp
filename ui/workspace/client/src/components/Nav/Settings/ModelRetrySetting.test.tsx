import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { RecoilRoot } from 'recoil';
import ModelRetrySetting, { normalizeModelMaxRetries } from './ModelRetrySetting';
import { serverPreferences } from '~/store/serverPreferences';
import { request } from 'librechat-data-provider';

jest.mock('~/hooks', () => ({
  useLocalize: () => (key: string, options: Record<string, unknown> = {}) =>
    key === 'com_lsm_model_max_retries_description'
      ? `Default ${options.default}; maximum ${options.maximum}`
      : 'Model request retries',
}));

jest.mock('librechat-data-provider', () => ({
  apiBaseUrl: () => '',
  request: { get: jest.fn(), patch: jest.fn() },
}));

const patch = jest.mocked(request.patch);
const get = jest.mocked(request.get);

beforeEach(async () => {
  get.mockResolvedValue({});
  patch.mockResolvedValue({});
  await serverPreferences.load('alice');
});

it('hydrates the account preference and saves an integer on blur', async () => {
  serverPreferences.set('modelMaxRetries', 12);
  await waitFor(() => expect(patch).toHaveBeenCalled());
  patch.mockClear();
  render(<RecoilRoot><ModelRetrySetting /></RecoilRoot>);
  const input = screen.getByRole('spinbutton', { name: 'Model request retries' });
  await waitFor(() => expect(input).toHaveValue(12));
  fireEvent.change(input, { target: { value: '45' } });
  fireEvent.blur(input);
  expect(serverPreferences.get('modelMaxRetries', 30)).toBe(45);
  await waitFor(() => expect(patch).toHaveBeenCalledWith(
    '/api/user/preferences?owner=alice',
    { modelMaxRetries: 45 },
  ));
});

it('defaults to thirty and restores a valid value after invalid input', async () => {
  render(<RecoilRoot><ModelRetrySetting /></RecoilRoot>);
  const input = screen.getByRole('spinbutton', { name: 'Model request retries' });
  expect(input).toHaveValue(30);
  fireEvent.change(input, { target: { value: '101' } });
  fireEvent.blur(input);
  expect(input).toHaveValue(30);
  fireEvent.change(input, { target: { value: '1.5' } });
  fireEvent.keyDown(input, { key: 'Enter' });
  expect(input).toHaveValue(30);
  fireEvent.change(input, { target: { value: '0' } });
  fireEvent.blur(input);
  await waitFor(() => expect(serverPreferences.get('modelMaxRetries', 30)).toBe(0));
  expect(screen.getByText('Default 30; maximum 100')).toBeInTheDocument();
});

it.each([0, 30, 100])('accepts boundary value %i', (value) => {
  expect(normalizeModelMaxRetries(value)).toBe(value);
});

it.each([-1, 101, 1.5, NaN, Infinity])('normalizes invalid value %s to the default', (value) => {
  expect(normalizeModelMaxRetries(value)).toBe(30);
});

it('restores the confirmed preference after a failed save', async () => {
  jest.spyOn(console, 'error').mockImplementation(() => undefined);
  patch.mockRejectedValue(new Error('offline'));
  render(<RecoilRoot><ModelRetrySetting /></RecoilRoot>);
  const input = screen.getByRole('spinbutton', { name: 'Model request retries' });
  fireEvent.change(input, { target: { value: '45' } });
  fireEvent.blur(input);
  expect(input).toHaveValue(45);
  await waitFor(() => expect(input).toHaveValue(30));
});
