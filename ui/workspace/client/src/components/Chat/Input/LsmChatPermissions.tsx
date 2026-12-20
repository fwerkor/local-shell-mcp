import { useEffect, useMemo, useState } from 'react';
import { useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query';
import ApprovalModeSetting from '../approval/ApprovalModeSetting';
import { request } from 'librechat-data-provider';
import useLocalize from '~/hooks/useLocalize';
import { useAgentPolicy, useMachinePolicy } from './useMachinePolicy';
import type { Access, ChatPolicy, Machines, DefaultAccess } from './useMachinePolicy';

type Scope = 'global' | 'project' | 'agent' | 'chat';
type Machine = { name: string; status: string };
type Project = { id: string; name: string };

const emptyMachines: Machines = {};
const scopeLabels = {
  chat: 'com_lsm_permission_chat',
  agent: 'com_ui_agent',
  project: 'com_lsm_permission_project',
  global: 'com_lsm_permission_global',
} as const;
const scopeHelp = {
  chat: 'com_lsm_permission_chat_help',
  agent: 'com_lsm_permission_agent_help',
  project: 'com_lsm_permission_project_help',
  global: 'com_lsm_permission_global_help',
} as const;

const levels = [
  { value: 'none', label: 'com_lsm_permission_none' },
  { value: 'read', label: 'com_lsm_permission_read' },
  { value: 'write', label: 'com_lsm_permission_write' },
] as const;

const inheritLevel = { value: 'inherit', label: 'com_lsm_permission_inherit' } as const;

const rank = { none: 0, read: 1, write: 2 };

function MachineAccessRow({
  machine,
  status,
  explicit,
  inherited,
  canInherit,
  inheritedSource,
  limitedTo,
  disabled,
  onChange,
}: {
  machine: string;
  status?: string;
  explicit?: Access;
  inherited: Access;
  canInherit: boolean;
  inheritedSource: string;
  limitedTo?: Access;
  disabled: boolean;
  onChange: (next: Access | 'inherit') => void;
}) {
  const localize = useLocalize();
  const selected = explicit ?? (canInherit ? 'inherit' : inherited);
  const description = () => {
    if (limitedTo !== undefined) {
      const access = localize(levels[rank[limitedTo]].label);
      return localize('com_lsm_permission_agent_limit', { access });
    }
    if (canInherit && explicit === undefined) {
      const access = localize(
        levels.find((level) => level.value === inherited)?.label ?? 'com_lsm_permission_none',
      );
      return `${localize('com_lsm_permission_inherited', { access })} · ${inheritedSource}`;
    }
    if (status === 'offline') return localize('com_lsm_permission_offline');
    if (status === 'disabled') return localize('com_lsm_permission_disabled');
    return localize(machine === 'local' ? 'com_lsm_permission_local' : 'com_lsm_permission_custom');
  };
  return (
    <div className="flex min-w-0 flex-wrap items-center justify-between gap-2 rounded-lg py-2">
      <div className="min-w-[5rem] flex-1">
        <div className="truncate text-sm font-medium text-text-primary" title={machine}>
          {machine}
        </div>
        <div className="mt-0.5 text-[11px] text-text-secondary">{description()}</div>
      </div>
      <div
        role="group"
        aria-label={localize('com_lsm_permission_machine_label', { machine })}
        className="flex max-w-full shrink-0 flex-wrap items-center gap-0.5 rounded-lg bg-surface-tertiary p-0.5"
      >
        {(canInherit ? [inheritLevel, ...levels] : levels).map(({ value, label }) => (
          <button
            type="button"
            key={value}
            aria-label={localize('com_lsm_permission_access_label', {
              machine,
              access: localize(label),
            })}
            aria-pressed={selected === value}
            disabled={disabled}
            onClick={() => onChange(value)}
            className={`min-w-8 rounded-md px-1.5 py-1.5 text-xs transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-text-primary disabled:opacity-50 ${
              selected === value
                ? 'bg-surface-primary font-semibold text-text-primary shadow-sm'
                : 'text-text-secondary hover:bg-surface-hover hover:text-text-primary'
            }`}
          >
            {localize(label)}
          </button>
        ))}
      </div>
    </div>
  );
}

/** Drop unsent machine overrides when this pane starts a fresh new-chat draft. */
export function clearDraftMachinePermissions(client: QueryClient, index = 0) {
  for (const query of client.getQueryCache().findAll({
    queryKey: ['lsm', 'draft-machine-permissions', index],
  })) {
    client.setQueryData(query.queryKey, {});
  }
}

/** Keep the unsent draft alive for the lifetime of the composer, not the dialog. */
export function useDraftMachinePermissions(
  conversationId?: string | null,
  projectId?: string | null,
  index = 0,
) {
  const client = useQueryClient();
  const hasChat = !!conversationId && !['new', 'new_conversation'].includes(conversationId);
  const draftKey = useMemo(
    () => ['lsm', 'draft-machine-permissions', index, projectId || ''],
    [index, projectId],
  );
  const draftQuery = useQuery<Record<string, Access>>({
    queryKey: draftKey,
    enabled: false,
    queryFn: async () => ({}),
  });
  useEffect(() => {
    if (hasChat) return;
    return () => {
      if (client.getQueryData(draftKey) !== undefined) client.setQueryData(draftKey, {});
    };
  }, [client, draftKey, hasChat]);
  return { draftKey, draftQuery };
}

export default function LsmChatPermissions({
  conversationId,
  projectId = null,
  agentId,
  draft,
}: {
  conversationId?: string | null;
  projectId?: string | null;
  agentId?: string | null;
  draft: ReturnType<typeof useDraftMachinePermissions>;
}) {
  const localize = useLocalize();
  const client = useQueryClient();
  const hasChat = !!conversationId && !['new', 'new_conversation'].includes(conversationId);
  const chatId = hasChat ? conversationId! : '';
  const [scope, setScope] = useState<Scope>('chat');
  const [selectedProjectId, setSelectedProjectId] = useState('');
  const { draftKey, draftQuery } = draft;

  const chat = useMachinePolicy<ChatPolicy>(
    ['lsm', 'chat-permissions', chatId],
    `/api/lsm/preferences/${encodeURIComponent(chatId)}`,
    hasChat,
  );
  // An explicit selection (including null for a plain model) wins over history.
  const candidate = agentId === undefined && hasChat ? chat.data?.agentId : agentId;
  const selectedAgentId = candidate?.startsWith('agent_') ? candidate : '';
  const agent = useAgentPolicy(selectedAgentId);
  const hasAgent = !!selectedAgentId;
  const associatedProject = (hasChat ? chat.data?.projectId : projectId) ?? '';
  const currentProject =
    scope === 'project' ? selectedProjectId || associatedProject : associatedProject;
  const machines = useQuery<{ machines: Machine[] }>({
    queryKey: ['lsm', 'permission-machines'],
    queryFn: () => request.get('/api/lsm/permissions/machines'),
    retry: false,
  });
  const global = useMachinePolicy(['lsm', 'permission-defaults'], '/api/lsm/permissions/defaults');
  const projects = useQuery<{ projects: Project[] }>({
    queryKey: ['lsm', 'permission-projects'],
    queryFn: () => request.get('/api/projects'),
    enabled: scope === 'project',
    retry: false,
  });
  const project = useMachinePolicy(
    ['lsm', 'permission-project', currentProject],
    `/api/lsm/permissions/projects/${encodeURIComponent(currentProject)}`,
    !!currentProject,
  );

  useEffect(() => {
    setScope('chat');
    setSelectedProjectId('');
  }, [chatId, hasChat, projectId, selectedAgentId]);

  const active = scope === 'agent' && !hasAgent ? 'chat' : scope;
  const scopes: Scope[] = hasAgent
    ? ['chat', 'agent', 'project', 'global']
    : ['chat', 'project', 'global'];
  const needsAgent = hasAgent && (active === 'chat' || active === 'agent');
  const isDraft = active === 'chat' && !hasChat;
  const selected = { global, project, agent, chat }[active];
  const explicit = (isDraft ? draftQuery.data : selected.machines) ?? emptyMachines;
  // Derive inheritance from the displayed overrides, including pending
  // parent edits, without refetching every project and chat on each save.
  const globalAccess = useMemo(
    () => ({
      ...global.data?.effective,
      ...global.machines,
    }),
    [global.data, global.machines],
  );
  const inherited = useMemo(
    () =>
      active === 'chat' && associatedProject
        ? { ...globalAccess, ...project.machines }
        : globalAccess,
    [active, associatedProject, globalAccess, project.machines],
  );

  // Mirror the server's Agent ceiling even for explicit chat overrides.
  function rowPolicy(machine: string) {
    const fromProject =
      active === 'chat' && associatedProject && project.machines?.[machine] !== undefined;
    const parent = inherited[machine] ?? 'none';
    const source = fromProject ? scopeLabels.project : scopeLabels.global;
    if (!needsAgent || agent.legacy) return { inherited: parent, source };

    const { defaultAccess } = agent;
    const followsGlobal = defaultAccess === 'inherit';
    const fallback = followsGlobal ? (globalAccess[machine] ?? 'none') : defaultAccess;
    if (active === 'agent') {
      return {
        inherited: fallback,
        source: followsGlobal ? scopeLabels.global : ('com_lsm_agent_machine_default' as const),
      };
    }
    const limit = agent.machines?.[machine] ?? fallback;
    const requested = explicit[machine] ?? parent;
    if (rank[limit] < rank[requested]) {
      return { inherited: limit, source: scopeLabels.agent, limitedTo: limit };
    }
    const fromAgent =
      limit === parent && (!followsGlobal || agent.machines?.[machine] !== undefined);
    return { inherited: parent, source: fromAgent ? scopeLabels.agent : source };
  }
  const machineNames = useMemo(
    () =>
      [
        ...new Set([
          ...(machines.data?.machines ?? []).map((item) => item.name),
          ...Object.keys(explicit),
          ...Object.keys(inherited),
          ...Object.keys(needsAgent ? (agent.machines ?? {}) : {}),
        ]),
      ].sort((a, b) => {
        if (a === 'local') return -1;
        if (b === 'local') return 1;
        return a.localeCompare(b);
      }),
    [machines.data, explicit, inherited, needsAgent, agent.machines],
  );
  const machineStatuses = useMemo(
    () => new Map((machines.data?.machines ?? []).map((item) => [item.name, item.status])),
    [machines.data],
  );

  const disabled =
    !machines.data ||
    !global.data ||
    (needsAgent && (!agent.data || agent.loading)) ||
    (active === 'agent' && (agent.legacy || agent.data?.isEditable === false)) ||
    (active === 'chat' && !!associatedProject && !project.data) ||
    (!isDraft && (!selected.data || selected.loading)) ||
    (active === 'project' && !currentProject);

  const savePolicy = (next: Machines) => {
    if (disabled) return;
    if (isDraft) {
      client.setQueryData(draftKey, next);
      return;
    }
    void selected.save(next);
  };

  const saveMachines = (machine: string, access: Access | 'inherit') => {
    const current = (isDraft ? client.getQueryData<Machines>(draftKey) : selected.current()) ?? {};
    if (access === (current[machine] ?? (active === 'global' ? inherited[machine] : 'inherit')))
      return;
    const next = { ...current };
    if (access === 'inherit') delete next[machine];
    else next[machine] = access;
    savePolicy(next);
  };

  const projectName = projects.data?.projects.find((item) => item.id === associatedProject)?.name;
  const isUnavailable =
    selected.isError ||
    (needsAgent && agent.isError) ||
    machines.isError ||
    global.isError ||
    (active === 'chat' && !!associatedProject && project.isError) ||
    (active === 'project' && (project.isError || projects.isError));

  return (
    <section aria-label={localize('com_lsm_permission_tool_permissions')} className="space-y-3">
      <div>
        <h3 className="text-sm font-semibold">{localize('com_lsm_permission_tool_permissions')}</h3>
        <p className="mt-1 text-xs text-text-secondary">
          {localize('com_lsm_permission_description')}
        </p>
        {isUnavailable ? (
          <p role="alert" className="mt-2 text-xs text-status-error">
            {localize('com_lsm_permission_error')}
          </p>
        ) : null}
      </div>
      <div
        className="flex shrink-0 gap-1 rounded-lg bg-surface-secondary p-1"
        role="group"
        aria-label={localize('com_lsm_permission_scope')}
      >
        {scopes.map((item) => (
          <button
            type="button"
            key={item}
            aria-pressed={active === item}
            className={`min-w-0 flex-1 break-words rounded-md px-1 py-2 text-xs transition-colors ${
              active === item
                ? 'bg-surface-primary font-semibold text-text-primary shadow-sm'
                : 'text-text-secondary hover:bg-surface-hover hover:text-text-primary'
            }`}
            onClick={() => setScope(item)}
          >
            {localize(scopeLabels[item])}
          </button>
        ))}
      </div>

      <div className="min-h-0">
        {active === 'agent' && agent.data && (
          <div className="mb-3 space-y-2 rounded-lg bg-surface-secondary px-3 py-2 text-xs">
            <h4 className="break-words font-semibold">{agent.data.name || selectedAgentId}</h4>
            <p className="text-text-secondary">{localize(scopeHelp.agent)}</p>
            {!agent.legacy && (
              <label className="flex flex-wrap items-center justify-between gap-2">
                {localize('com_lsm_agent_machine_default')}
                <select
                  aria-label={localize('com_lsm_agent_machine_default')}
                  className="max-w-full rounded-md border border-border-medium bg-surface-primary p-1.5"
                  value={agent.defaultAccess}
                  disabled={disabled}
                  onChange={(event) => void agent.setDefault(event.target.value as DefaultAccess)}
                >
                  <option value="inherit">
                    {localize('com_lsm_agent_machine_inherit_global')}
                  </option>
                  {levels.map(({ value, label }) => (
                    <option key={value} value={value}>
                      {localize(label)}
                    </option>
                  ))}
                </select>
              </label>
            )}
          </div>
        )}
        {needsAgent && agent.legacy && (
          <p className="mb-2 text-xs text-text-secondary">
            {localize('com_lsm_agent_machine_legacy')}
          </p>
        )}
        {active === 'project' &&
          (associatedProject ? (
            <div className="mb-3 rounded-lg bg-surface-secondary px-3 py-2 text-xs text-text-secondary">
              {projectName || localize('com_lsm_permission_current_project')}
            </div>
          ) : (
            <label className="mb-3 block text-xs text-text-secondary">
              {localize('com_lsm_permission_select_project')}
              <select
                aria-label={localize('com_lsm_permission_select_project')}
                value={selectedProjectId}
                onChange={(event) => setSelectedProjectId(event.target.value)}
                className="mt-1 w-full rounded-lg border border-border-medium bg-surface-primary px-3 py-2 text-sm text-text-primary"
              >
                <option value="">
                  {localize('com_lsm_permission_select_project_placeholder')}
                </option>
                {(projects.data?.projects ?? []).map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.name}
                  </option>
                ))}
              </select>
            </label>
          ))}
        {needsAgent && !agent.data ? (
          !agent.isError && (
            <p className="text-xs text-text-secondary">
              {localize('com_lsm_agent_machine_loading')}
            </p>
          )
        ) : active === 'agent' && agent.legacy ? null : active === 'project' && !currentProject ? (
          <p className="py-4 text-center text-xs text-text-secondary">
            {localize('com_lsm_permission_select_project_help')}
          </p>
        ) : (
          <>
            <div className="mb-1 flex items-center justify-between">
              <h3 className="text-xs font-semibold text-text-secondary">
                {localize('com_lsm_permission_machines')}
              </h3>
              {selected.saving && (
                <span role="status" className="text-xs text-text-secondary">
                  {localize('com_ui_saving')}
                </span>
              )}
              {active === 'global' ? (
                <span className="text-[11px] text-text-secondary">
                  {localize('com_lsm_permission_default_write')}
                </span>
              ) : (
                <button
                  type="button"
                  disabled={disabled || Object.keys(explicit).length === 0}
                  onClick={() => savePolicy({})}
                  className="rounded px-1.5 py-1 text-xs text-text-secondary hover:bg-surface-hover hover:text-text-primary disabled:opacity-50"
                >
                  {localize('com_lsm_permission_reset_all')}
                </button>
              )}
            </div>
            {machineNames.length === 0 && !machines.isFetching && (
              <p className="py-4 text-xs text-text-secondary">
                {localize('com_lsm_permission_empty')}
              </p>
            )}
            <div className="divide-y divide-border-light">
              {machineNames.map((machine) => {
                const policy = rowPolicy(machine);
                return (
                  <MachineAccessRow
                    key={machine}
                    machine={machine}
                    status={machineStatuses.get(machine)}
                    explicit={explicit[machine]}
                    inherited={policy.inherited}
                    limitedTo={policy.limitedTo}
                    canInherit={active !== 'global'}
                    disabled={disabled}
                    inheritedSource={localize(policy.source)}
                    onChange={(next) => saveMachines(machine, next)}
                  />
                );
              })}
            </div>
          </>
        )}
        {active === 'chat' && hasChat && <ApprovalModeSetting conversationId={chatId} />}
        {active !== 'agent' && (
          <p className="mt-3 text-[11px] text-text-secondary">{localize(scopeHelp[active])}</p>
        )}
      </div>
    </section>
  );
}
