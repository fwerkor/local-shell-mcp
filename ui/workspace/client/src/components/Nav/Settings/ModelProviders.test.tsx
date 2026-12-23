/** @jest-environment-options {"url":"https://lsm.invalid/"} */
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { request } from 'librechat-data-provider';
import { Dialog, DialogPanel, DialogTitle } from '@headlessui/react';
import ModelProviders from './ModelProviders';
import SettingsDialog from './Dialog';

let mockLocale: string = 'en';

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
  SettingsTabValues: { GENERAL: 'general' },
  QueryKeys: { models: 'models', endpoints: 'endpoints', tokenConfig: 'tokenConfig' },
  request: { get: jest.fn(), post: jest.fn(), put: jest.fn(), patch: jest.fn(), delete: jest.fn() },
}));
jest.mock('~/components/Endpoints/SamplingFields', () => ({
  __esModule: true,
  default: () => null,
  samplingDraft: () => ({}),
  parseSampling: () => ({}),
}));

// Keep the actual settings dialog, sidebar and channel editor mounted together
// while isolating unrelated settings sections and application providers.
jest.mock('~/hooks', () => ({
  useLocalize: () => jest.requireMock('~/hooks/useLocalize').default(),
}));
jest.mock('@librechat/client', () => ({
  Button: ({ variant, size, ...props }: React.ComponentProps<'button'> & { variant?: string; size?: string }) => <button {...props} />,
  useMediaQuery: () => false,
}));
jest.mock('~/utils', () => ({ cn: (...classes: string[]) => classes.filter(Boolean).join(' ') }));
jest.mock('./context', () => ({ useSettingsContext: () => ({}) }));
jest.mock('./types', () => ({
  TABS: [{ id: 'models', labelKey: 'com_lsm_channel_provider', sections: [] }],
}));
jest.mock('./Content', () => ({
  __esModule: true,
  default: ({ query }: { query: string }) => {
    const Cmp = jest.requireActual('./ModelProviders').default;
    return query.trim() ? <div>Filtered settings</div> : <Cmp />;
  },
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


it('updates the default base URL when switching protocol before a custom URL is entered', async () => {
  mount();
  await screen.findByText(/No channels added yet/);
  fireEvent.click(screen.getByRole('button', { name: 'Add channel' }));
  fireEvent.click(screen.getByRole('menuitem', { name: 'Manual configuration' }));
  expect(screen.getByLabelText('Model API base URL')).toHaveValue('https://api.openai.com/v1');
  fireEvent.change(screen.getByLabelText('Model provider'), { target: { value: 'anthropic' } });
  expect(screen.getByLabelText('Model API base URL')).toHaveValue('https://api.anthropic.com/v1');
});

it('uses the existing channel form for the fourth, Responses protocol', async () => {
  await addChannel();
  const protocol = screen.getByLabelText('Model provider');
  fireEvent.change(protocol, { target: { value: 'openai-responses' } });
  expect(screen.getByLabelText('Model API base URL')).toHaveValue('https://api.deepseek.com');
  expect(toggle()).toBeChecked();
  await screen.findByText('Discovered 2 models');
  expect(post).toHaveBeenCalledWith(path + '/discover', {
    provider: 'openai-responses', base_url: 'https://api.deepseek.com', api_key: 'key',
  });
  fireEvent.click(screen.getByRole('button', { name: 'Save model channel' }));
  await screen.findByText('Channel saved.');
  expect(put).toHaveBeenCalledWith(path, expect.objectContaining({
    provider: 'openai-responses', auto_discover: true,
  }));
});

it('installs a provider plugin and uses the unified OAuth code flow', async () => {
  get.mockImplementation(async (target) => target.endsWith('/plugins') ?
    { plugins: [], installed: {} } : { providers: [] });
  post.mockImplementation(async (_target, body) => {
    const params = body as Record<string, unknown>;
    if (params.action === 'install') return { plugin: 'fixture', plugins: ['fixture'], installed: { fixture: 'fixture-plugin@1' } };
    if (params.action === 'inspect') return { providers: [{ id: 'fixture', name: 'Fixture', methods: [{ index: 0, type: 'oauth', label: 'Browser' }] }] };
    if (params.action === 'prompt') return { complete: true };
    if (params.action === 'authorize') return { flow: 'fixture-flow', url: 'https://login.example.invalid/authorize', instructions: 'Enter the fixture code', method: 'code' };
    if (params.action === 'status') return { state: 'pending' };
    return { ok: true };
  });
  mount();
  await screen.findByText(/No channels added yet/);
  fireEvent.click(screen.getByRole('button', { name: 'Add channel' }));
  expect(screen.queryByRole('menuitem', { name: 'Continue with ChatGPT' })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('menuitem', { name: 'Plugin integration' }));
  const dialog = screen.getByRole('dialog');
  expect(await within(dialog).findByText('No plugins installed yet. Install one below to get started.')).toBeInTheDocument();
  expect(within(dialog).queryByRole('combobox')).not.toBeInTheDocument();
  expect(within(dialog).getByRole('link', { name: 'OpenCode ecosystem' })).toHaveAttribute('href', 'https://opencode.ai/docs/ecosystem/');
  fireEvent.change(within(dialog).getByPlaceholderText('package@version'), { target: { value: 'fixture-plugin@1' } });
  fireEvent.click(within(dialog).getByRole('button', { name: 'Install plugin' }));
  await screen.findByText('fixture-plugin@1');
  fireEvent.click(within(dialog).getByRole('button', { name: 'Connect channel' }));
  await screen.findByRole('option', { name: 'Browser' });
  fireEvent.click(within(dialog).getByRole('button', { name: 'Continue' }));
  fireEvent.click(await within(dialog).findByRole('button', { name: 'Start authorization' }));
  expect(await within(dialog).findByText('Enter the fixture code')).toBeInTheDocument();
  const code = within(dialog).getByLabelText('Authorization code');
  expect(code).toHaveAttribute('type', 'text');
  expect(code).toHaveAttribute('autocomplete', 'off');
  fireEvent.change(code, { target: { value: 'fixture-code' } });
  fireEvent.click(within(dialog).getByRole('button', { name: 'Complete authorization' }));
  await waitFor(() => expect(post).toHaveBeenCalledWith(path + '/plugins', {
    action: 'code', flow: 'fixture-flow', code: 'fixture-code',
  }));
  fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
  await waitFor(() => expect(post).toHaveBeenCalledWith(path + '/plugins', { action: 'cancel', flow: 'fixture-flow' }));
});

it('offers plugin reauthorization for a legacy account without changing the channel name', async () => {
  get.mockImplementation(async (target) => target.endsWith('/plugins') ?
    { plugins: ['fixture'], installed: { fixture: 'fixture-plugin' } } :
    { providers: [{ ...existing, name: 'Legacy', auth_method: 'chatgpt', oauth_error: 'reconnect', configured: false }] });
  post.mockResolvedValue({ providers: [{ id: 'fixture', name: 'Fixture', methods: [{ index: 0, type: 'api', label: 'API key' }] }] });
  mount();
  fireEvent.click(await screen.findByRole('button', { name: 'Reauthorize' }));
  const dialog = await screen.findByRole('dialog');
  await waitFor(() => expect(within(dialog).getByRole('button', { name: 'Continue' })).toBeEnabled());
  fireEvent.click(within(dialog).getByRole('button', { name: 'Continue' }));
  const name = await within(dialog).findByLabelText('Channel name');
  expect(name).toHaveValue('Legacy');
  expect(name).toBeDisabled();
  fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
});

it('lets a manual channel switch provider protocol and keeps it locked for account or plugin channels', async () => {
  get.mockResolvedValue({ providers: [existing, { ...existing, name: 'Account', auth_method: 'chatgpt', oauth_error: null }] });
  mount();
  fireEvent.click(await screen.findByRole('button', { name: 'Edit DeepSeek' }));
  const protocol = screen.getByLabelText('Model provider');
  expect(protocol).toBeEnabled();
  fireEvent.change(protocol, { target: { value: 'anthropic' } });
  expect(protocol).toHaveValue('anthropic');
  expect(screen.getByLabelText('Model API base URL')).toHaveValue('https://api.deepseek.com');
  fireEvent.click(screen.getByRole('button', { name: 'Save model channel' }));
  await screen.findByText('Channel saved.');
  expect(put).toHaveBeenCalledWith(path, expect.objectContaining({
    provider: 'anthropic', base_url: 'https://api.deepseek.com',
  }));
  fireEvent.click(await screen.findByRole('button', { name: 'Edit Account' }));
  expect(screen.getByLabelText('Model provider')).toBeDisabled();
});

it('keeps provider protocol locked for a built-in legacy channel', async () => {
  get.mockResolvedValue({ providers: [{
    provider: 'openai', base_url: 'https://api.openai.com/v1', models: ['gpt-4.1-mini'],
    auto_discover: false, configured: true, source: 'saved',
  }] });
  mount();
  fireEvent.click(await screen.findByRole('button', { name: 'Edit OpenAI Chat Completions (legacy)' }));
  expect(screen.getByLabelText('Model provider')).toBeDisabled();
  expect(screen.getByLabelText('Model provider')).toHaveValue('openai');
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

it('labels provider plugin IDs consistently in the channel list and editor', async () => {
  get.mockResolvedValue({ providers: [{ ...existing, name: 'OpenAI-Codex', provider_plugin: 'linked' }] });
  mount();
  expect(await screen.findByText(/Plugin: linked/)).toBeInTheDocument();
  expect(screen.queryByText(/OpenCode: linked/)).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Edit OpenAI-Codex' }));
  expect(within(screen.getByRole('dialog')).getByText('Plugin: linked')).toBeInTheDocument();
});

it('manages individual packages and protects plugins used by existing channels', async () => {
  const registry = { plugins: ['linked', 'spare'], installed: { linked: 'linked@1', spare: 'spare@1' } };
  get.mockImplementation(async (target) => target.endsWith('/plugins') ? registry :
    { providers: [{ ...existing, name: 'Work account', provider_plugin: 'linked' }] });
  post.mockImplementation(async (_target, body) => {
    const params = body as Record<string, unknown>;
    if (params.action === 'update') return { ...registry, installed: { linked: 'linked@1', spare: 'spare@2' } };
    if (params.action === 'remove') return { plugins: ['linked'], installed: { linked: 'linked@1' } };
    throw new Error('Unexpected action');
  });
  mount();
  await screen.findByText('Work account');
  fireEvent.click(screen.getByRole('button', { name: 'Manage plugins' }));
  const linked = await screen.findByRole('listitem', { name: 'linked' });
  const spare = screen.getByRole('listitem', { name: 'spare' });
  expect(within(linked).getByText('Channels: Work account')).toBeInTheDocument();
  expect(within(linked).getByRole('button', { name: 'Delete' })).toBeDisabled();
  fireEvent.click(within(spare).getByRole('button', { name: 'Update' }));
  fireEvent.change(within(spare).getByLabelText('Update source (package, version or path)'), { target: { value: 'spare@2' } });
  fireEvent.click(within(spare).getByRole('button', { name: 'Update' }));
  await within(spare).findByText('spare@2');
  expect(post).toHaveBeenCalledWith(path + '/plugins', { action: 'update', plugin: 'spare', source: 'spare@2' });
  fireEvent.click(within(spare).getByRole('button', { name: 'Delete' }));
  expect(post).toHaveBeenCalledTimes(1);
  fireEvent.click(within(spare).getByRole('button', { name: 'Cancel' }));
  fireEvent.click(within(spare).getByRole('button', { name: 'Delete' }));
  fireEvent.click(within(spare).getByRole('button', { name: 'Confirm delete' }));
  await waitFor(() => expect(screen.queryByRole('listitem', { name: 'spare' })).not.toBeInTheDocument());
  expect(post).toHaveBeenCalledWith(path + '/plugins', { action: 'remove', plugin: 'spare' });
});

it('retries a failed registry load and shows server errors without dismissing the dialog', async () => {
  let fail = true;
  get.mockImplementation(async (target) => {
    if (!target.endsWith('/plugins')) return { providers: [] };
    if (fail) throw new Error('offline');
    return { plugins: ['spare'], installed: { spare: 'spare@1' } };
  });
  post.mockRejectedValue({ response: { data: { detail: 'Plugin operation rejected' } } });
  mount();
  await screen.findByText(/No channels added yet/);
  fireEvent.click(screen.getByRole('button', { name: 'Manage plugins' }));
  await screen.findByRole('alert');
  fail = false;
  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
  const spare = await screen.findByRole('listitem', { name: 'spare' });
  fireEvent.click(within(spare).getByRole('button', { name: 'Connect channel' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('Plugin operation rejected');
  expect(screen.getByRole('dialog', { name: 'Manage plugins' })).toBeInTheDocument();
});

it('keeps an in-progress plugin authorization mounted when the browser fills settings search', async () => {
  get.mockImplementation(async (target) => target.endsWith('/plugins') ?
    { plugins: ['fixture'], installed: { fixture: 'fixture-plugin' } } : { providers: [] });
  post.mockImplementation(async (_target, body) => {
    const params = body as Record<string, unknown>;
    if (params.action === 'inspect') return { providers: [{ id: 'fixture', name: 'Fixture', methods: [{ index: 0, type: 'oauth', label: 'Browser' }] }] };
    if (params.action === 'prompt') return { complete: true };
    if (params.action === 'authorize') return { flow: 'fixture-flow', url: 'https://login.example.invalid/authorize', instructions: 'Paste callback URL', method: 'code' };
    if (params.action === 'status') return { state: 'pending' };
    return { ok: true };
  });
  render(<QueryClientProvider client={new QueryClient()}>
    <SettingsDialog open initialTab="models" onOpenChange={jest.fn()} />
  </QueryClientProvider>);
  await screen.findByText(/No channels added yet/);
  const search = screen.getByRole('searchbox');
  expect(search).toHaveAttribute('autocomplete', 'off');
  // An unfocused password-manager input must not trigger a settings search.
  fireEvent.change(search, { target: { value: 'saved-user' } });
  expect(search).toHaveValue('');
  expect(screen.queryByText('Filtered settings')).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Add channel' }));
  fireEvent.click(screen.getByRole('menuitem', { name: 'Plugin integration' }));
  await waitFor(() => expect(search).toBeDisabled());
  const dialog = await screen.findByRole('dialog', { name: 'Manage plugins' });
  await waitFor(() => expect(within(dialog).getByRole('button', { name: 'Connect channel' })).toBeEnabled());
  fireEvent.click(within(dialog).getByRole('button', { name: 'Connect channel' }));
  await within(dialog).findByRole('option', { name: 'Browser' });
  fireEvent.click(within(dialog).getByRole('button', { name: 'Continue' }));
  fireEvent.click(await within(dialog).findByRole('button', { name: 'Start authorization' }));
  await within(dialog).findByText('Paste callback URL');
  fireEvent.change(search, { target: { value: 'saved-user' } });
  expect(search).toHaveValue('');
  expect(dialog).toBeInTheDocument();
  expect(screen.queryByText('Filtered settings')).not.toBeInTheDocument();
  expect(post).not.toHaveBeenCalledWith(path + '/plugins', { action: 'cancel', flow: 'fixture-flow' });
  fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
  await waitFor(() => expect(search).toBeEnabled());
  expect(post).toHaveBeenCalledWith(path + '/plugins', { action: 'cancel', flow: 'fixture-flow' });
  act(() => search.focus());
  fireEvent.change(search, { target: { value: 'models' } });
  expect(search).toHaveValue('models');
  expect(screen.getByText('Filtered settings')).toBeInTheDocument();
});

it('toggles a channel independently of its refresh and edit controls', async () => {
  get.mockResolvedValue({ providers: [existing] });
  jest.mocked(request.patch).mockImplementation(async () => {
    get.mockResolvedValue({ providers: [{ ...existing, enabled: false }] });
    return {};
  });
  mount();
  const enabled = await screen.findByRole('switch', { name: 'DeepSeek: Enabled' });
  expect(enabled).toBeChecked();
  fireEvent.click(enabled);
  await waitFor(() => expect(enabled).not.toBeChecked());
  expect(request.patch).toHaveBeenCalledWith(path, { name: 'DeepSeek', enabled: false });
  expect(screen.getByRole('button', { name: 'Refresh DeepSeek' })).toBeEnabled();
  expect(screen.getByRole('button', { name: 'Edit DeepSeek' })).toBeEnabled();
});

it('opens a deletion confirmation dialog before issuing a delete', async () => {
  get.mockResolvedValue({ providers: [existing] });
  jest.mocked(request.delete).mockResolvedValue({});
  mount();
  fireEvent.click(await screen.findByRole('button', { name: 'Delete DeepSeek' }));
  const dialog = await screen.findByRole('dialog', { name: 'Delete DeepSeek' });
  expect(request.delete).not.toHaveBeenCalled();
  fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  fireEvent.click(screen.getByRole('button', { name: 'Delete DeepSeek' }));
  fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Confirm delete: DeepSeek' }));
  await waitFor(() => expect(request.delete).toHaveBeenCalledWith(path + '?name=DeepSeek'));
});


it('uses direct network mode for discovery and saving only when selected', async () => {
  await addChannel();
  const advanced = screen.getByText('Advanced Settings');
  expect(advanced.closest('details')).not.toHaveAttribute('open');
  fireEvent.click(advanced);
  fireEvent.click(screen.getByLabelText('Connect directly (ignore environment proxies)'));
  fireEvent.change(screen.getByLabelText('DNS override (optional)'), { target: { value: '192.0.2.42' } });
  await screen.findByText('Discovered 2 models');
  expect(post).toHaveBeenLastCalledWith(path + '/discover', expect.objectContaining({
    network_mode: 'direct', dns_override: '192.0.2.42',
  }));
  fireEvent.click(screen.getByRole('button', { name: 'Save model channel' }));
  await screen.findByText('Channel saved.');
  expect(put).toHaveBeenCalledWith(path, expect.objectContaining({ network_mode: 'direct', dns_override: '192.0.2.42' }));
});

it('submits Qoder CN PAT once without another browser authorization', async () => {
  get.mockImplementation(async (target) => target.endsWith('/plugins')
    ? { plugins: ['fixture'], installed: { fixture: 'fixture-plugin' } } : { providers: [] });
  post.mockImplementation(async (_target, body) => {
    const params = body as Record<string, unknown>;
    if (params.action === 'inspect') return { providers: [
      { id: 'qoder-cn', name: 'Qoder CN', methods: [{ index: 1, type: 'oauth', label: 'PAT' }] },
    ] };
    if (params.action === 'prompt') return (params.answers as Record<string, string>).pat
      ? { complete: true } : { question: { type: 'password', key: 'pat', message: 'Personal token' } };
    if (params.action === 'authorize') return { flow: 'exchange', method: 'auto',
      url: 'https://qoder.cn/account/integrations', instructions: 'Create a PAT' };
    return { state: 'pending' };
  });
  mount();
  await screen.findByText(/No channels added yet/);
  fireEvent.click(screen.getByRole('button', { name: 'Manage plugins' }));
  const dialog = within(screen.getByRole('dialog'));
  fireEvent.click(await dialog.findByRole('button', { name: 'Connect channel' }));
  await dialog.findByRole('option', { name: 'PAT' });
  fireEvent.click(dialog.getByRole('button', { name: 'Continue' }));
  const field = await dialog.findByLabelText('Personal token');
  expect(field).toHaveAttribute('type', 'password');
  fireEvent.change(field, { target: { value: 'pt-fixture' } });
  fireEvent.click(dialog.getByRole('button', { name: 'Connect account' }));
  await waitFor(() => expect(post).toHaveBeenCalledWith(path + '/plugins', { action: 'status', flow: 'exchange' }));
  expect(dialog.queryByRole('link')).not.toBeInTheDocument();
  fireEvent.click(dialog.getByRole('button', { name: 'Cancel' }));
});
