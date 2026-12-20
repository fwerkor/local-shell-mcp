import { useState } from 'react';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { request } from 'librechat-data-provider';
import LsmChatPermissions, {
  clearDraftMachinePermissions,
  useDraftMachinePermissions,
} from './LsmChatPermissions';
import { changeLanguageSafely } from '~/locales/i18n';

jest.mock('librechat-data-provider', () => ({
  QueryKeys: { agent: 'agent', agents: 'agents' },
  request: { get: jest.fn(), put: jest.fn(), patch: jest.fn() },
}));

const get = request.get as jest.Mock;
const put = request.put as jest.Mock;
const patch = request.patch as jest.Mock;
const agentUrl = '/api/agents/agent_1';
let agent: Record<string, unknown>;
let lastAgentId: string | undefined;

function Harness({
  conversationId,
  projectId,
  agentId,
}: {
  conversationId: string;
  projectId?: string;
  agentId?: string | null;
}) {
  const [open, setOpen] = useState(false);
  const draft = useDraftMachinePermissions(conversationId, projectId);
  return (
    <>
      <button aria-label="Manage" onClick={() => setOpen(!open)} />
      {open && (
        <LsmChatPermissions
          conversationId={conversationId}
          projectId={projectId}
          agentId={agentId}
          draft={draft}
        />
      )}
    </>
  );
}

function mount(conversationId: string, projectId?: string, agentId?: string | null) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(
    <QueryClientProvider client={client}>
      <Harness conversationId={conversationId} projectId={projectId} agentId={agentId} />
    </QueryClientProvider>,
  );
  return { ...view, client };
}

beforeEach(async () => {
  await changeLanguageSafely('zh-Hans');
  get.mockReset();
  put.mockReset();
  agent = {
    id: 'agent_1',
    name: 'Automaintainer',
    machine_default_permission: 'none',
    machine_permissions: {},
  };
  lastAgentId = undefined;
  patch.mockReset().mockImplementation((_url, changes) => {
    agent = { ...agent, ...changes };
    return Promise.resolve(agent);
  });
  put.mockImplementation((_url: string, payload: unknown) => Promise.resolve(payload));
  get.mockImplementation((url: string) => {
    if (url === agentUrl) return Promise.resolve(agent);
    if (url === '/api/lsm/approval/chat-1') {
      return Promise.resolve({ mode: 'inherit', effective: 'automatic' });
    }
    if (url === '/api/lsm/permissions/machines') {
      return Promise.resolve({
        machines: [
          { name: 'local', status: 'online' },
          { name: 'worker1', status: 'offline' },
        ],
      });
    }
    if (url === '/api/lsm/permissions/defaults') {
      return Promise.resolve({
        machines: {},
        effective: { local: 'write', worker1: 'write' },
      });
    }
    if (url === '/api/lsm/permissions/projects/project-1') {
      return Promise.resolve({
        machines: { worker1: 'write' },
        effective: { local: 'write', worker1: 'write' },
      });
    }
    if (url === '/api/projects')
      return Promise.resolve({ projects: [{ id: 'project-1', name: 'Project A' }] });
    if (url === '/api/lsm/preferences/chat-1') {
      return Promise.resolve({
        machines: { local: 'write' },
        effective: { local: 'write', worker1: 'write' },
        projectId: 'project-1',
        agentId: lastAgentId,
        web: true,
        mcp: false,
        memory: true,
        lsm: true,
      });
    }
    return Promise.reject(new Error(`Unexpected request: ${url}`));
  });
});

afterEach(async () => {
  await changeLanguageSafely('en');
  document.documentElement.classList.remove('dark');
});

describe.each(['light', 'dark'])('%s theme', (theme) => {
  it('exposes all scopes and visually distinct machine choices in the shared panel', async () => {
    document.documentElement.classList.toggle('dark', theme === 'dark');
    mount('new');
    fireEvent.click(screen.getByRole('button', { name: 'Manage' }));
    expect(screen.getByRole('region', { name: '工具权限' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '当前会话' })).toHaveAttribute(
      'aria-pressed',
      'true',
    );
    fireEvent.click(screen.getByRole('button', { name: '全局默认' }));

    const write = await screen.findByRole('button', { name: 'local 读写' });
    await waitFor(() => expect(write).not.toBeDisabled());
    expect(write).toHaveAttribute('aria-pressed', 'true');
    expect(screen.queryByRole('button', { name: 'local 继承' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '全部恢复继承' })).not.toBeInTheDocument();
    expect(screen.getByText('本机')).toHaveClass('text-text-secondary');
    fireEvent.click(screen.getByRole('button', { name: 'local 只读' }));
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/lsm/permissions/defaults', {
        machines: { local: 'read' },
      }),
    );

    fireEvent.click(screen.getByRole('button', { name: 'Manage' }));
    expect(screen.queryByRole('region', { name: '工具权限' })).not.toBeInTheDocument();
  });
});

it('can edit project defaults independently when starting a project chat', async () => {
  mount('new', 'project-1');
  fireEvent.click(screen.getByRole('button', { name: 'Manage' }));
  expect(screen.getByRole('button', { name: '当前会话' })).toHaveAttribute('aria-pressed', 'true');
  fireEvent.click(screen.getByRole('button', { name: '项目默认' }));
  await screen.findByRole('button', { name: 'worker1 读写' });
  await waitFor(() =>
    expect(screen.getByRole('button', { name: 'worker1 读写' })).toHaveAttribute(
      'aria-pressed',
      'true',
    ),
  );
  expect(screen.getByText('继承 · 读写 · 全局默认')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'local 继承' })).toHaveAttribute(
    'aria-pressed',
    'true',
  );
  await waitFor(() =>
    expect(screen.getByRole('button', { name: 'worker1 继承' })).not.toBeDisabled(),
  );
  fireEvent.click(screen.getByRole('button', { name: 'worker1 继承' }));
  await waitFor(() =>
    expect(put).toHaveBeenCalledWith('/api/lsm/permissions/projects/project-1', { machines: {} }),
  );
});

it('shows inherited machine access in a saved chat and leaves token scopes untouched', async () => {
  mount('chat-1');
  fireEvent.click(screen.getByRole('button', { name: 'Manage' }));
  expect(screen.getByRole('button', { name: '当前会话' })).toHaveAttribute('aria-pressed', 'true');
  await waitFor(() =>
    expect(screen.getByRole('button', { name: 'worker1 继承' })).toHaveAttribute(
      'aria-pressed',
      'true',
    ),
  );
  await screen.findByText('继承 · 读写 · 项目默认');
  expect(screen.getByRole('button', { name: 'worker1 读写' })).toHaveAttribute(
    'aria-pressed',
    'false',
  );
  await waitFor(() =>
    expect(screen.getByRole('button', { name: 'local 继承' })).not.toBeDisabled(),
  );

  fireEvent.click(screen.getByRole('button', { name: 'local 继承' }));
  await waitFor(() =>
    expect(put).toHaveBeenCalledWith('/api/lsm/preferences/chat-1', {
      machines: {},
    }),
  );
  expect(put.mock.calls[0][1]).not.toHaveProperty('scopes');
  expect(put.mock.calls[0][1]).not.toHaveProperty('token');
});

it('renders permissions in the selected non-Chinese language', async () => {
  await changeLanguageSafely('en');
  mount('new');
  fireEvent.click(screen.getByRole('button', { name: 'Manage' }));
  expect(screen.getByRole('button', { name: 'Global defaults' })).toBeInTheDocument();
  expect(await screen.findByRole('button', { name: 'local Read/write' })).toBeInTheDocument();
});

it('keeps new-chat machine overrides local to the draft without changing defaults', async () => {
  const { client } = mount('new', 'project-1');
  fireEvent.click(screen.getByRole('button', { name: 'Manage' }));
  const read = await screen.findByRole('button', { name: 'local 只读' });
  await waitFor(() => expect(read).not.toBeDisabled());
  fireEvent.click(read);
  expect(client.getQueryData(['lsm', 'draft-machine-permissions', 0, 'project-1'])).toEqual({
    local: 'read',
  });
  expect(put).not.toHaveBeenCalled();
  const reset = screen.getByRole('button', { name: 'local 继承' });
  await waitFor(() => expect(reset).not.toBeDisabled());
  fireEvent.click(reset);
  await waitFor(() =>
    expect(client.getQueryData(['lsm', 'draft-machine-permissions', 0, 'project-1'])).toEqual({}),
  );
});

it('clears new-chat machine overrides when that pane starts another draft', async () => {
  const { client } = mount('new', 'project-1');
  fireEvent.click(screen.getByRole('button', { name: 'Manage' }));
  const read = await screen.findByRole('button', { name: 'local 只读' });
  await waitFor(() => expect(read).not.toBeDisabled());
  fireEvent.click(read);
  expect(client.getQueryData(['lsm', 'draft-machine-permissions', 0, 'project-1'])).toEqual({
    local: 'read',
  });
  clearDraftMachinePermissions(client, 0);
  expect(client.getQueryData(['lsm', 'draft-machine-permissions', 0, 'project-1'])).toEqual({});
  fireEvent.click(screen.getByRole('button', { name: 'Manage' }));
  fireEvent.click(screen.getByRole('button', { name: 'Manage' }));
  expect(await screen.findByRole('button', { name: 'local 只读' })).toHaveAttribute(
    'aria-pressed',
    'false',
  );
});

it('preserves draft permissions when the tool dialog closes and reopens', async () => {
  const { client } = mount('new', 'project-1');
  const trigger = screen.getByRole('button', { name: 'Manage' });
  fireEvent.click(trigger);
  const read = await screen.findByRole('button', { name: 'local 只读' });
  await waitFor(() => expect(read).not.toBeDisabled());
  fireEvent.click(read);
  fireEvent.click(trigger);
  expect(client.getQueryData(['lsm', 'draft-machine-permissions', 0, 'project-1'])).toEqual({
    local: 'read',
  });
  fireEvent.click(trigger);
  expect(await screen.findByRole('button', { name: 'local 只读' })).toHaveAttribute(
    'aria-pressed',
    'true',
  );
  expect(put).not.toHaveBeenCalled();
});

it('can explicitly choose the same permission as the inherited value and reset every draft override', async () => {
  const { client } = mount('new', 'project-1');
  fireEvent.click(screen.getByRole('button', { name: 'Manage' }));
  const key = ['lsm', 'draft-machine-permissions', 0, 'project-1'];
  const write = await screen.findByRole('button', { name: 'local 读写' });
  await waitFor(() => expect(write).not.toBeDisabled());
  expect(write).toHaveAttribute('aria-pressed', 'false');
  fireEvent.click(write);
  await waitFor(() => expect(write).toHaveAttribute('aria-pressed', 'true'));
  fireEvent.click(screen.getByRole('button', { name: 'worker1 无' }));
  expect(client.getQueryData(key)).toEqual({ local: 'write', worker1: 'none' });
  const reset = screen.getByRole('button', { name: '全部恢复继承' });
  await waitFor(() => expect(reset).not.toBeDisabled());
  fireEvent.click(reset);
  expect(client.getQueryData(key)).toEqual({});
  await waitFor(() =>
    expect(screen.getByRole('button', { name: 'local 继承' })).toHaveAttribute(
      'aria-pressed',
      'true',
    ),
  );
  expect(screen.getByRole('button', { name: 'worker1 继承' })).toHaveAttribute(
    'aria-pressed',
    'true',
  );
  expect(put).not.toHaveBeenCalled();
});

it('resets all saved overrides in the current scope only', async () => {
  mount('chat-1');
  fireEvent.click(screen.getByRole('button', { name: 'Manage' }));
  const reset = screen.getByRole('button', { name: '全部恢复继承' });
  await waitFor(() => expect(reset).not.toBeDisabled());
  fireEvent.click(reset);
  await waitFor(() =>
    expect(put).toHaveBeenCalledWith('/api/lsm/preferences/chat-1', {
      machines: {},
    }),
  );
  fireEvent.click(screen.getByRole('button', { name: '项目默认' }));
  await waitFor(() => expect(reset).not.toBeDisabled());
  fireEvent.click(reset);
  await waitFor(() =>
    expect(put).toHaveBeenCalledWith('/api/lsm/permissions/projects/project-1', {
      machines: {},
    }),
  );
});

const projectUrl = '/api/lsm/permissions/projects/project-1';

async function openProject() {
  const view = mount('chat-1');
  fireEvent.click(screen.getByRole('button', { name: 'Manage' }));
  fireEvent.click(screen.getByRole('button', { name: '项目默认' }));
  const read = await screen.findByRole('button', { name: 'local 只读' });
  await waitFor(() => expect(read).toBeEnabled());
  return { ...view, read };
}

function delaySave() {
  let resolve!: (value: unknown) => void;
  let reject!: (error: Error) => void;
  put.mockReturnValueOnce(
    new Promise((res, rej) => {
      resolve = res;
      reject = rej;
    }),
  );
  return { resolve, reject };
}

it('keeps project controls responsive and saves only the latest queued map without refetching', async () => {
  const { read, client } = await openProject();
  const first = delaySave();
  const last = delaySave();
  get.mockClear();

  fireEvent.click(read);
  await waitFor(() => expect(read).toHaveAttribute('aria-pressed', 'true'));
  const none = screen.getByRole('button', { name: 'worker1 无' });
  expect(none).toBeEnabled();
  fireEvent.click(none);
  fireEvent.click(screen.getByRole('button', { name: 'local 无' }));
  await waitFor(() => expect(none).toHaveAttribute('aria-pressed', 'true'));
  expect(put).toHaveBeenCalledTimes(1);
  expect(put).toHaveBeenCalledWith(projectUrl, { machines: { local: 'read', worker1: 'write' } });

  first.resolve({ machines: { local: 'read', worker1: 'write' } });
  const machines = { local: 'none', worker1: 'none' };
  await waitFor(() => expect(put).toHaveBeenNthCalledWith(2, projectUrl, { machines }));
  expect(none).toHaveAttribute('aria-pressed', 'true');
  last.resolve({ machines, effective: machines });
  await waitFor(() => expect(screen.queryByRole('status')).not.toBeInTheDocument());
  expect(client.getQueryData(['lsm', 'permission-project', 'project-1'])).toEqual({
    machines,
    effective: machines,
  });
  expect(get).not.toHaveBeenCalled();
  expect(put).toHaveBeenCalledTimes(2);
});

it('keeps a queued reset across reopening and derives chat inheritance from pending defaults', async () => {
  const { read } = await openProject();
  const first = delaySave();
  fireEvent.click(read);
  await waitFor(() => expect(read).toHaveAttribute('aria-pressed', 'true'));
  fireEvent.click(screen.getByRole('button', { name: '全部恢复继承' }));
  const trigger = screen.getByRole('button', { name: 'Manage' });
  fireEvent.click(trigger);
  fireEvent.click(trigger);
  expect(await screen.findByText('继承 · 读写 · 全局默认')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: '全局默认' }));
  const globalRead = screen.getByRole('button', { name: 'worker1 只读' });
  await waitFor(() => expect(globalRead).toBeEnabled());
  fireEvent.click(globalRead);
  await waitFor(() =>
    expect(put).toHaveBeenCalledWith('/api/lsm/permissions/defaults', {
      machines: { worker1: 'read' },
    }),
  );
  fireEvent.click(screen.getByRole('button', { name: '当前会话' }));
  expect(await screen.findByText('继承 · 只读 · 全局默认')).toBeInTheDocument();
  first.resolve({ machines: { local: 'read', worker1: 'write' } });
  await waitFor(() => expect(put).toHaveBeenLastCalledWith(projectUrl, { machines: {} }));
});

it('retains newer edits after an earlier failure and reconciles only the failed policy', async () => {
  const { read } = await openProject();
  const first = delaySave();
  const last = delaySave();
  get.mockClear();
  fireEvent.click(read);
  fireEvent.click(screen.getByRole('button', { name: 'worker1 无' }));
  first.reject(new Error('timeout'));
  await waitFor(() =>
    expect(put).toHaveBeenNthCalledWith(2, projectUrl, {
      machines: { local: 'read', worker1: 'none' },
    }),
  );
  expect(get).not.toHaveBeenCalled();
  last.reject(new Error('save failed'));
  expect(await screen.findByRole('alert')).toBeInTheDocument();
  await waitFor(() => expect(read).toBeEnabled());
  expect(read).toHaveAttribute('aria-pressed', 'false');
  expect(get.mock.calls).toEqual([[projectUrl]]);
});

it('updates chat machines without replacing newer feature settings from the shared cache', async () => {
  const { client } = mount('chat-1');
  fireEvent.click(screen.getByRole('button', { name: 'Manage' }));
  const none = await screen.findByRole('button', { name: 'local 无' });
  await waitFor(() => expect(none).toBeEnabled());
  const save = delaySave();
  const key = ['lsm', 'chat-permissions', 'chat-1'];
  const original = client.getQueryData<object>(key);
  fireEvent.click(none);
  client.setQueryData(key, { ...original, web: false });
  await waitFor(() => expect(none).toHaveAttribute('aria-pressed', 'true'));
  save.resolve({ ...original, machines: { local: 'none' } });
  await waitFor(() =>
    expect(client.getQueryData(key)).toMatchObject({
      machines: { local: 'none' },
      web: false,
      projectId: 'project-1',
    }),
  );
});

it.each([undefined, 'openAI__model'])(
  'keeps the three scopes without a saved agent (%s)',
  async (id) => {
    mount('new', undefined, id);
    fireEvent.click(screen.getByRole('button', { name: 'Manage' }));
    await screen.findByRole('button', { name: 'local 继承' });
    expect(screen.queryByRole('button', { name: '智能体' })).not.toBeInTheDocument();
    expect(get.mock.calls.some(([url]) => url.startsWith('/api/agents/'))).toBe(false);
  },
);

it('shows the agent ceiling on both explicit and inherited chat permissions and edits only that agent', async () => {
  const { client } = mount('chat-1', undefined, 'agent_1');
  fireEvent.click(screen.getByRole('button', { name: 'Manage' }));
  const tabs = screen.getByRole('group', { name: '权限配置范围' });
  expect(Array.from(tabs.querySelectorAll('button'), (button) => button.textContent)).toEqual([
    '当前会话',
    '智能体',
    '项目默认',
    '全局默认',
  ]);
  await waitFor(() => expect(screen.getAllByText('智能体限制 · 无')).toHaveLength(2));
  expect(screen.getByRole('button', { name: 'local 读写' })).toHaveAttribute(
    'aria-pressed',
    'true',
  );
  fireEvent.click(screen.getByRole('button', { name: '智能体' }));
  expect(screen.getByText('Automaintainer')).toBeInTheDocument();
  const defaults = screen.getByRole('combobox', { name: '默认机器权限' });
  expect(defaults).toHaveValue('none');
  fireEvent.change(defaults, { target: { value: 'inherit' } });
  await waitFor(() =>
    expect(patch).toHaveBeenCalledWith(agentUrl, { machine_default_permission: 'inherit' }),
  );
  await waitFor(() =>
    expect(client.getQueryData(['agent', 'agent_1'])).toMatchObject({
      machine_default_permission: 'inherit',
    }),
  );
  fireEvent.click(screen.getByRole('button', { name: 'local 只读' }));
  await waitFor(() =>
    expect(patch).toHaveBeenLastCalledWith(agentUrl, { machine_permissions: { local: 'read' } }),
  );
  fireEvent.click(screen.getByRole('button', { name: '当前会话' }));
  expect(await screen.findByText('智能体限制 · 只读')).toBeInTheDocument();
  expect(screen.getByText('继承 · 读写 · 项目默认')).toBeInTheDocument();
  expect(put).not.toHaveBeenCalled();
});

it('keeps a queued agent override and default together without affecting the draft', async () => {
  const { client } = mount('new', 'project-1', 'agent_1');
  let finish!: (saved: unknown) => void;
  patch.mockReturnValueOnce(
    new Promise((resolve) => {
      finish = resolve;
    }),
  );
  fireEvent.click(screen.getByRole('button', { name: 'Manage' }));
  fireEvent.click(screen.getByRole('button', { name: '智能体' }));
  const read = await screen.findByRole('button', { name: 'local 只读' });
  await waitFor(() => expect(read).toBeEnabled());
  fireEvent.click(read);
  fireEvent.change(screen.getByRole('combobox'), { target: { value: 'write' } });
  fireEvent.click(screen.getByRole('button', { name: '当前会话' }));
  expect(await screen.findByText('智能体限制 · 只读')).toBeInTheDocument();
  expect(patch).toHaveBeenCalledTimes(1);
  finish({ ...agent, machine_permissions: { local: 'read' } });
  await waitFor(() =>
    expect(patch).toHaveBeenNthCalledWith(2, agentUrl, {
      machine_permissions: { local: 'read' },
      machine_default_permission: 'write',
    }),
  );
  expect(client.getQueryData(['lsm', 'draft-machine-permissions', 0, 'project-1'])).toBeUndefined();
  expect(put).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: '智能体' }));
  fireEvent.click(screen.getByRole('button', { name: '全部恢复继承' }));
  await waitFor(() =>
    expect(patch).toHaveBeenLastCalledWith(agentUrl, { machine_permissions: {} }),
  );
});

it('does not migrate legacy per-tool agents on opening the panel', async () => {
  agent = { id: 'agent_1', name: 'Legacy', tools: ['file_read'] };
  mount('chat-1', undefined, 'agent_1');
  fireEvent.click(screen.getByRole('button', { name: 'Manage' }));
  fireEvent.click(screen.getByRole('button', { name: '智能体' }));
  await screen.findByText(/旧版逐工具权限/);
  expect(screen.queryByRole('button', { name: 'local 读写' })).not.toBeInTheDocument();
  expect(patch).not.toHaveBeenCalled();
});

it('uses the last run when restoring an agent chat with no composer selection', async () => {
  lastAgentId = 'agent_1';
  mount('chat-1');
  fireEvent.click(screen.getByRole('button', { name: 'Manage' }));
  fireEvent.click(await screen.findByRole('button', { name: '智能体' }));
  expect(await screen.findByText('Automaintainer')).toBeInTheDocument();
});

it('does not restore a stale agent after switching to a plain model', async () => {
  lastAgentId = 'agent_1';
  mount('chat-1', undefined, null);
  fireEvent.click(screen.getByRole('button', { name: 'Manage' }));
  await screen.findByText('继承 · 读写 · 项目默认');
  expect(screen.queryByRole('button', { name: '智能体' })).not.toBeInTheDocument();
  expect(get).not.toHaveBeenCalledWith(agentUrl);
});

it('restores the saved agent policy if an edit fails', async () => {
  patch.mockRejectedValueOnce(new Error('failed'));
  mount('new', undefined, 'agent_1');
  fireEvent.click(screen.getByRole('button', { name: 'Manage' }));
  fireEvent.click(screen.getByRole('button', { name: '智能体' }));
  const defaults = await screen.findByRole('combobox');
  await waitFor(() => expect(defaults).toBeEnabled());
  fireEvent.change(defaults, { target: { value: 'write' } });
  expect(await screen.findByRole('alert')).toBeInTheDocument();
  await waitFor(() => expect(defaults).toHaveValue('none'));
  expect(put).not.toHaveBeenCalled();
});
