/** @jest-environment-options {"url":"https://lsm.invalid/"} */
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { request } from 'librechat-data-provider';
import { Dialog, DialogPanel, DialogTitle } from '@headlessui/react';
import ModelProviders, { isLoopback } from './ModelProviders';

let mockLocale: 'en' | 'zh-Hans' = 'en';

jest.mock('~/hooks/useLocalize', () => ({
  __esModule: true,
  default: () => (key: string, options: Record<string, unknown> = {}) => {
    const messages = mockLocale === 'zh-Hans'
      ? jest.requireActual('~/locales/zh-Hans/translation.json')
      : jest.requireActual('~/locales/en/translation.json');
    return (messages[key] ?? key).replace(/\{\{([^}]+)\}\}/g, (_: string, name: string) =>
      String(options[name] ?? ''));
  },
}));

jest.mock('librechat-data-provider', () => ({
  apiBaseUrl: () => '',
  QueryKeys: { models: 'models', endpoints: 'endpoints', tokenConfig: 'tokenConfig' },
  request: { get: jest.fn(), post: jest.fn(), put: jest.fn(), delete: jest.fn() },
}));
jest.mock('~/components/Endpoints/SamplingFields', () => ({
  __esModule: true,
  default: () => null,
  samplingDraft: () => ({}),
  parseSampling: () => ({}),
}));

const get = jest.mocked(request.get);
const post = jest.mocked(request.post);
const put = jest.mocked(request.put);
const path = '/api/lsm/providers';
const catalog = { models: ['flash', 'pro'], model_contexts: { flash: 1048576 } };
const toggle = () => screen.getByRole('switch', { name: 'Automatically discover model information' });
const existing = {
  name: 'DeepSeek', provider: 'openai', base_url: 'https://api.deepseek.com',
  models: ['old', 'flash'], model_contexts: { flash: 65536 },
  model_context_overrides: { flash: 65536 }, discovered_model_contexts: { flash: 1048576 },
  auto_discover: true, configured: true, source: 'named',
};

function mount() {
  return render(<QueryClientProvider client={new QueryClient()}><ModelProviders /></QueryClientProvider>);
}

async function addChannel() {
  mount();
  await screen.findByText(/No channels added yet/);
  fireEvent.click(screen.getByRole('button', { name: 'Add channel' }));
  fireEvent.click(screen.getByRole('menuitem', { name: 'Manual configuration' }));
  fireEvent.change(screen.getByLabelText('Channel name'), { target: { value: 'DeepSeek' } });
  fireEvent.change(screen.getByLabelText('Model API base URL'), { target: { value: 'https://api.deepseek.com' } });
  fireEvent.change(screen.getByLabelText('Model API key'), { target: { value: 'key' } });
}

beforeEach(() => {
  get.mockResolvedValue({ providers: [] });
  put.mockResolvedValue({});
  post.mockResolvedValue(catalog);
});

it('defaults to automatic mode and previews metadata; saves only explicit context overrides', async () => {
  await addChannel();
  expect(within(screen.getByRole('dialog', { name: 'Add channel' })).getByRole('switch')).toBeChecked();
  expect(screen.queryByLabelText('Model identifiers')).not.toBeInTheDocument();
  await screen.findByText('Discovered 2 models');
  expect(post).toHaveBeenCalledWith(path + '/discover', {
    provider: 'openai', base_url: 'https://api.deepseek.com', api_key: 'key',
  });
  expect(screen.getByLabelText('Context window for flash')).toHaveAttribute('placeholder', '1048576');
  fireEvent.change(screen.getByLabelText('Context window for pro'), { target: { value: '8192' } });
  fireEvent.click(screen.getByRole('button', { name: 'Save model channel' }));
  await screen.findByText('Channel saved.');
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  expect(put).toHaveBeenCalledWith(path, expect.objectContaining({
    auto_discover: true, models: ['flash', 'pro'], model_contexts: { pro: 8192 },
  }));
});

it('saves automatic mode before preview finishes using the authoritative server discovery', async () => {
  await addChannel();
  fireEvent.click(screen.getByRole('button', { name: 'Save model channel' }));
  await screen.findByText('Channel saved.');
  expect(put).toHaveBeenCalledWith(path, expect.objectContaining({
    auto_discover: true, models: [], model_contexts: {},
  }));
});

it('does not turn off the toggle on preview failure; manual fallback is explicit', async () => {
  post.mockRejectedValueOnce(new Error('List unavailable'));
  await addChannel();
  await screen.findByText(/List unavailable/);
  expect(toggle()).toBeChecked();
  expect(put).not.toHaveBeenCalled();
  fireEvent.click(toggle());
  expect(toggle()).not.toBeChecked();
  fireEvent.change(screen.getByLabelText('Model identifiers'), { target: { value: 'manual' } });
  fireEvent.change(screen.getByLabelText('Context window for manual'), { target: { value: '8192' } });
  fireEvent.click(screen.getByRole('button', { name: 'Save model channel' }));
  await screen.findByText('Channel saved.');
  expect(post).toHaveBeenCalledTimes(1);
  expect(put).toHaveBeenCalledWith(path, expect.objectContaining({
    auto_discover: false, models: ['manual'], model_contexts: { manual: 8192 },
  }));
});

it('replaces removed models and preserves explicit overrides in auto mode', async () => {
  get.mockResolvedValue({ providers: [existing] });
  mount();
  fireEvent.click(await screen.findByRole('button', { name: 'Edit DeepSeek' }));
  await screen.findByText('Discovered 2 models');
  expect(screen.queryByLabelText('Context window for old')).not.toBeInTheDocument();
  expect(screen.getByLabelText('Context window for flash')).toHaveValue(65536);
  expect(post).toHaveBeenCalledWith(path + '/discover', {
    provider: 'openai', base_url: 'https://api.deepseek.com', existing_channel: 'DeepSeek',
  });
  fireEvent.click(screen.getByRole('button', { name: 'Save model channel' }));
  await waitFor(() => expect(put).toHaveBeenCalledWith(path, expect.objectContaining({
    auto_discover: true, models: ['flash', 'pro'], model_contexts: { flash: 65536 },
  })));
});

it('freezes current effective metadata when disabling auto mode', async () => {
  get.mockResolvedValue({ providers: [existing] });
  mount();
  fireEvent.click(await screen.findByRole('button', { name: 'Edit DeepSeek' }));
  await screen.findByText('Discovered 2 models');
  fireEvent.click(toggle());
  expect(screen.getByLabelText('Model identifiers')).toHaveValue('flash\npro');
  expect(screen.getByLabelText('Context window for flash')).toHaveValue(65536);
  fireEvent.click(screen.getByRole('button', { name: 'Save model channel' }));
  await screen.findByText('Channel saved.');
  expect(put).toHaveBeenCalledWith(path, expect.objectContaining({
    auto_discover: false, models: ['flash', 'pro'], model_contexts: { flash: 65536 },
  }));
});

it('ignores late discovery replies after switching to manual mode', async () => {
  let resolve: (value: typeof catalog) => void = () => {};
  post.mockImplementationOnce(() => new Promise((done) => { resolve = done; }));
  await addChannel();
  await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
  fireEvent.click(toggle());
  fireEvent.change(screen.getByLabelText('Model identifiers'), { target: { value: 'manual' } });
  await act(async () => { resolve(catalog); });
  expect(screen.getByLabelText('Model identifiers')).toHaveValue('manual');
});

it('refreshes saved automatic channels immediately without editing', async () => {
  get.mockResolvedValue({ providers: [existing] });
  post.mockResolvedValueOnce({ providers: [existing] });
  mount();
  fireEvent.click(await screen.findByRole('button', { name: 'Refresh DeepSeek' }));
  await screen.findByText('Model information refreshed.');
  expect(post).toHaveBeenCalledWith(path + '/refresh', { channel: 'DeepSeek' });
  expect(put).not.toHaveBeenCalled();
});


it('uses the existing channel form for the fourth, Responses protocol', async () => {
  await addChannel();
  const protocol = screen.getByLabelText('Model provider');
  fireEvent.change(protocol, { target: { value: 'openai-responses' } });
  expect(screen.getByLabelText('Model API base URL')).toHaveValue('https://api.openai.com/v1');
  expect(toggle()).toBeChecked();
  await screen.findByText('Discovered 2 models');
  expect(post).toHaveBeenCalledWith(path + '/discover', {
    provider: 'openai-responses', base_url: 'https://api.openai.com/v1', api_key: 'key',
  });
  fireEvent.click(screen.getByRole('button', { name: 'Save model channel' }));
  await screen.findByText('Channel saved.');
  expect(put).toHaveBeenCalledWith(path, expect.objectContaining({
    provider: 'openai-responses', auto_discover: true,
  }));
});

it('recognizes loopback hosts without relying on the API address', () => {
  for (const host of ['localhost', '127.0.0.1', '127.1.2.3', '[::1]', '::1']) {
    expect(isLoopback(host)).toBe(true);
  }
  for (const host of ['192.168.1.1', 'localhost.example.org', '127.0.0.1.example.org', 'lsm.invalid']) {
    expect(isLoopback(host)).toBe(false);
  }
});

it('offers the Google account channel and shows the usage notice once', async () => {
  const popup = jest.spyOn(window, 'open').mockReturnValue(null);
  try {
    post.mockResolvedValueOnce({ flow: 'agy-flow', authorization_url: 'https://accounts.google.com/example', manual: true });
    get.mockImplementation(async (target) => target.includes('/oauth/status') ?
      { status: 'pending' } : { providers: [] });
    mount();
    await screen.findByText(/No channels added yet/);
    fireEvent.click(screen.getByRole('button', { name: 'Add channel' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Continue with Antigravity' }));
    const dialog = screen.getByRole('dialog', { name: 'Connect account' });
    expect(within(dialog).getByText(/your Google account/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Start authorization' }));
    await screen.findByLabelText('Full callback URL');
    expect(post).toHaveBeenCalledWith(path + '/oauth/start', {
      method: 'antigravity', name: 'Antigravity', reauthorize: false, manual: true,
    });
  } finally {
    popup.mockRestore();
  }
});

it('does not repeat the usage notice when reauthorizing', async () => {
  const popup = jest.spyOn(window, 'open').mockReturnValue(null);
  try {
    get.mockResolvedValue({
      providers: [{
        name: 'Antigravity', provider: 'antigravity', base_url: 'https://daily-cloudcode-pa.googleapis.com',
        models: ['gemini-3.7-flash'], configured: true, auth_method: 'antigravity', source: 'named',
      }],
    });
    mount();
    fireEvent.click(await screen.findByRole('button', { name: 'Reauthorize' }));
    const dialog = screen.getByRole('dialog', { name: 'Connect account' });
    expect(within(dialog).queryByText(/your Google account/)).not.toBeInTheDocument();
  } finally {
    popup.mockRestore();
  }
});

it('shows the remote callback instructions before opening the official authorization page', async () => {
  const popup = jest.spyOn(window, 'open').mockReturnValue(null);
  try {
    post.mockResolvedValueOnce({ flow: 'mock-flow', authorization_url: 'https://auth.openai.com/example', manual: true });
    get.mockImplementation(async (target) => target.includes('/oauth/status') ?
      { status: 'pending' } : { providers: [] });
    mount();
    await screen.findByText(/No channels added yet/);
    fireEvent.click(screen.getByRole('button', { name: 'Add channel' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Continue with ChatGPT' }));
    expect(screen.getByRole('dialog', { name: 'Connect account' })).toBeInTheDocument();
    expect(popup).not.toHaveBeenCalled();
    expect(post).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Start authorization' }));
    const field = await screen.findByLabelText('Full callback URL');
    expect(popup).toHaveBeenCalledTimes(1);
    expect(post).toHaveBeenCalledWith(path + '/oauth/start', {
      method: 'chatgpt', name: 'Codex', reauthorize: false, manual: true,
    });
    expect(screen.getByRole('button', { name: 'Complete authorization' })).toBeDisabled();
    fireEvent.change(field, { target: { value: 'http://127.0.0.1:1455/auth/callback?code=mock' } });
    fireEvent.click(screen.getByRole('button', { name: 'Complete authorization' }));
    await waitFor(() => expect(post).toHaveBeenCalledWith(path + '/oauth/status?flow=mock-flow', {
      callback_url: 'http://127.0.0.1:1455/auth/callback?code=mock',
    }));
    expect(await screen.findByRole('button', { name: 'Completing authorization…' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  } finally {
    popup.mockRestore();
  }
});

it('allows pasting the same callback when the local listener is unreachable', async () => {
  const popup = jest.spyOn(window, 'open').mockReturnValue(null);
  try {
    post.mockResolvedValueOnce({ flow: 'container-flow', authorization_url: 'https://auth.openai.com/example', manual: false });
    get.mockImplementation(async (target) => target.includes('/oauth/status') ?
      { status: 'pending' } : { providers: [] });
    mount();
    await screen.findByText(/No channels added yet/);
    fireEvent.click(screen.getByRole('button', { name: 'Add channel' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Continue with ChatGPT' }));
    const start = screen.queryByRole('button', { name: 'Start authorization' });
    if (start) fireEvent.click(start);
    fireEvent.click(await screen.findByText('Callback not received?'));
    const field = await screen.findByLabelText('Full callback URL');
    fireEvent.change(field, { target: { value: 'http://127.0.0.1:1455/auth/callback?code=mock&state=mock' } });
    fireEvent.click(screen.getByRole('button', { name: 'Complete authorization' }));
    await waitFor(() => expect(post).toHaveBeenCalledWith(path + '/oauth/status?flow=container-flow', {
      callback_url: 'http://127.0.0.1:1455/auth/callback?code=mock&state=mock',
    }));
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
  } finally {
    popup.mockRestore();
  }
});

it('localizes the manual account authorization instructions and callback controls', async () => {
  mockLocale = 'zh-Hans';
  const popup = jest.spyOn(window, 'open').mockReturnValue(null);
  try {
    post.mockResolvedValueOnce({ flow: 'localized-flow', authorization_url: 'https://auth.openai.com/example', manual: true });
    get.mockImplementation(async (target) => target.includes('/oauth/status') ?
      { status: 'pending' } : { providers: [] });
    mount();
    const messages = jest.requireActual('~/locales/zh-Hans/translation.json');
    fireEvent.click(await screen.findByRole('button', { name: messages.com_lsm_channel_add }));
    fireEvent.click(screen.getByRole('menuitem', { name: '使用 ChatGPT 账号继续' }));
    expect(screen.getByRole('dialog', { name: '连接账号' })).toBeInTheDocument();
    expect(screen.getByText('当前通过非回环地址访问 LSM 实例，需要手动完成 OAuth 回调。')).toBeInTheDocument();
    expect(screen.getByText(/出现连接错误属于正常现象/)).toBeInTheDocument();
    expect(screen.getByText(/请勿在其他地方分享此链接/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '开始授权' }));
    expect(await screen.findByLabelText('完整回调 URL')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '完成授权' })).toBeDisabled();
    expect(screen.getByRole('link', { name: '重新打开授权页面' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: messages.com_ui_cancel }));
  } finally {
    popup.mockRestore();
    mockLocale = 'en';
  }
});


it('opens the editor above settings and cancels without modifying the saved channel', async () => {
  get.mockResolvedValue({ providers: [{ ...existing, auto_discover: false }] });
  const closeSettings = jest.fn();
  render(<QueryClientProvider client={new QueryClient()}>
    <Dialog open onClose={closeSettings}>
      <DialogPanel><DialogTitle>Settings</DialogTitle><ModelProviders /></DialogPanel>
    </Dialog>
  </QueryClientProvider>);
  const parent = screen.getByRole('dialog', { name: 'Settings' });
  fireEvent.click(await screen.findByRole('button', { name: 'Edit DeepSeek' }));
  const editor = screen.getByRole('dialog', { name: 'Edit DeepSeek' });
  expect(editor).toBeInTheDocument();
  expect(parent).not.toContainElement(editor);
  fireEvent.change(within(editor).getByLabelText('Channel name'), { target: { value: 'Unsaved' } });
  fireEvent.click(within(editor).getByRole('button', { name: 'Cancel' }));
  await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Edit DeepSeek' })).not.toBeInTheDocument());
  expect(closeSettings).not.toHaveBeenCalled();
  expect(put).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: 'Edit DeepSeek' }));
  expect(screen.getByLabelText('Channel name')).toHaveValue('DeepSeek');
  fireEvent.click(screen.getByRole('button', { name: 'Close' }));
  expect(screen.queryByRole('dialog', { name: 'Edit DeepSeek' })).not.toBeInTheDocument();
});

it('keeps the modal and draft visible when saving fails', async () => {
  get.mockResolvedValue({ providers: [{ ...existing, auto_discover: false }] });
  put.mockRejectedValueOnce(new Error('Unable to save channel'));
  mount();
  fireEvent.click(await screen.findByRole('button', { name: 'Edit DeepSeek' }));
  const editor = screen.getByRole('dialog', { name: 'Edit DeepSeek' });
  fireEvent.change(within(editor).getByLabelText('Channel name'), { target: { value: 'Renamed' } });
  fireEvent.click(within(editor).getByRole('button', { name: 'Save model channel' }));
  expect(await within(editor).findByRole('alert')).toHaveTextContent('Unable to save channel');
  expect(within(editor).getByLabelText('Channel name')).toHaveValue('Renamed');
  expect(within(editor).getByRole('button', { name: 'Save model channel' })).toBeEnabled();
});

it('creates a virtual channel in the modal editor with per-model member mappings', async () => {
  const backup = { ...existing, name: 'Backup', models: ['pro'], model_contexts: { pro: 32768 } };
  get.mockResolvedValue({ providers: [existing, backup] });
  mount();
  await screen.findByRole('button', { name: 'Edit DeepSeek' });
  fireEvent.click(screen.getByRole('button', { name: 'Add channel' }));
  fireEvent.click(screen.getByRole('menuitem', { name: 'Virtual channel' }));
  expect(screen.getByRole('dialog', { name: 'Add channel' })).toBeInTheDocument();
  expect(screen.queryByLabelText('Model API base URL')).not.toBeInTheDocument();
  fireEvent.change(screen.getByLabelText('Channel name'), { target: { value: 'Pool' } });
  fireEvent.change(screen.getByLabelText('Routing strategy'), { target: { value: 'weighted_round_robin' } });
  expect(screen.getByRole('switch', { name: 'Session affinity' })).toBeChecked();
  fireEvent.click(screen.getByRole('button', { name: 'Add model' }));
  fireEvent.change(screen.getByLabelText('Model identifiers'), { target: { value: 'alias' } });
  const members = screen.getByLabelText('Add member');
  fireEvent.change(members, { target: { value: '1' } });
  fireEvent.change(members, { target: { value: '1' } });
  fireEvent.change(screen.getAllByLabelText('Weight')[0], { target: { value: '3' } });
  expect(screen.getByText(/Context window: 32,768/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Save model channel' }));
  await screen.findByText('Channel saved.');
  expect(put).toHaveBeenCalledWith(path, {
    name: 'Pool', provider: 'virtual', strategy: 'weighted_round_robin', session_affinity: true,
    routes: { alias: [{ channel: 'DeepSeek', model: 'flash', weight: 3 }, { channel: 'Backup', model: 'pro', weight: 1 }] },
    model_sampling: {},
  });
  expect(post).not.toHaveBeenCalled();
});

it('allows nested virtual members while excluding self and channels that would create cycles', async () => {
  const virtual = (name: string, model: string, channel: string, target: string) => ({
    ...existing, name, provider: 'virtual', models: [model], base_url: '',
    model_contexts: { [model]: 32768 }, auto_discover: false,
    routes: { [model]: [{ channel, model: target, weight: 1 }] },
    strategy: 'priority', session_affinity: true,
  });
  const child = virtual('Child', 'child', 'DeepSeek', 'flash');
  const parent = virtual('Parent', 'parent', 'Child', 'child');
  const ancestor = virtual('Ancestor', 'ancestor', 'Parent', 'parent');
  const independent = virtual('Independent', 'other', 'DeepSeek', 'old');
  get.mockResolvedValue({ providers: [existing, child, parent, ancestor, independent] });
  mount();
  fireEvent.click(await screen.findByRole('button', { name: 'Edit Parent' }));
  const select = screen.getByLabelText('Add member');
  expect(within(select).queryByRole('option', { name: 'Parent / parent' })).not.toBeInTheDocument();
  expect(within(select).queryByRole('option', { name: 'Ancestor / ancestor' })).not.toBeInTheDocument();
  const option = within(select).getByRole('option', { name: 'Independent / other' });
  fireEvent.change(select, { target: { value: (option as HTMLOptionElement).value } });
  fireEvent.click(screen.getByRole('button', { name: 'Save model channel' }));
  await screen.findByText('Channel saved.');
  expect(put).toHaveBeenCalledWith(path, expect.objectContaining({
    routes: { parent: [{ channel: 'Child', model: 'child', weight: 1 },
      { channel: 'Independent', model: 'other', weight: 1 }] },
  }));
});
