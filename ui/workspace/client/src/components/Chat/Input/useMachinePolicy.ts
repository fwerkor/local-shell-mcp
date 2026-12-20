import { useQuery, useQueryClient } from '@tanstack/react-query';
import { QueryKeys, request } from 'librechat-data-provider';
import type { Agent } from 'librechat-data-provider';

export type Access = 'none' | 'read' | 'write';
type Flags = { web: boolean; mcp: boolean; memory: boolean };
export type Machines = Record<string, Access>;
type Policy = { machines: Machines; effective: Machines };
export type ChatPolicy = Policy & Flags & { projectId: string | null; agentId?: string };

export type DefaultAccess = Access | 'inherit';
type Edit<T> = { pending?: T; failed?: boolean };

function useMachineEdits<T>(key: string[], url: string, persist: (next: T) => Promise<void>) {
  const client = useQueryClient();
  // Keep unsaved choices separate from server data so refetches (including
  // chat feature updates) and reopening the dialog cannot discard them.
  const editKey = ['lsm', 'machine-edits', url];
  const edit = useQuery<Edit<T>>({ queryKey: editKey, enabled: false });
  const pending = () => client.getQueryData<Edit<T>>(editKey)?.pending;

  const save = async (machines: T) => {
    const saving = !!pending();
    client.setQueryData<Edit<T>>(editKey, { pending: machines });
    if (saving) return;

    // Each save replaces the entire map. Send the first edit immediately, then
    // only the latest snapshot accumulated during each in-flight request.
    for (let next = pending(); next; next = pending()) {
      let failed = false;
      try {
        await persist(next);
      } catch {
        failed = true;
      }
      if (pending() !== next) continue;
      client.setQueryData<Edit<T>>(editKey, { failed });
      if (failed) void client.invalidateQueries({ queryKey: key, exact: true });
    }
  };

  return { pending, draft: edit.data?.pending, failed: edit.data?.failed, save };
}

export function useMachinePolicy<T extends Policy = Policy>(
  key: string[],
  url: string,
  enabled = true,
) {
  const client = useQueryClient();
  const policy = useQuery<T>({
    queryKey: key,
    queryFn: () => request.get(url),
    enabled,
    retry: false,
  });
  const edit = useMachineEdits<Machines>(key, url, async (machines) => {
    const saved: T = await request.put(url, { machines });
    await client.cancelQueries({ queryKey: key, exact: true });
    client.setQueryData<T>(key, (prev) =>
      prev ? { ...prev, machines: saved.machines, effective: saved.effective } : saved,
    );
  });
  return {
    data: policy.data,
    machines: edit.draft ?? policy.data?.machines,
    current: () => edit.pending() ?? client.getQueryData<T>(key)?.machines,
    saving: !!edit.draft,
    isError: policy.isError || edit.failed,
    loading: policy.isFetching && !edit.draft,
    save: edit.save,
  };
}

type AgentChanges = Pick<Agent, 'machine_permissions' | 'machine_default_permission'>;

export function useAgentPolicy(agentId: string) {
  const client = useQueryClient();
  const key = [QueryKeys.agent, agentId];
  const url = `/api/agents/${encodeURIComponent(agentId)}`;
  const policy = useQuery<Agent>({
    queryKey: key,
    queryFn: () => request.get(url),
    enabled: !!agentId,
    retry: false,
  });
  const edit = useMachineEdits<AgentChanges>(key, url, async (changes) => {
    const saved: Agent = await request.patch(url, changes);
    await client.cancelQueries({ queryKey: key, exact: true });
    client.setQueryData(key, saved);
    void client.invalidateQueries({ queryKey: [...key, 'expanded'] });
    void client.invalidateQueries({ queryKey: [...key, 'versions'] });
    void client.invalidateQueries({ queryKey: [QueryKeys.agents] });
  });
  const legacy =
    !!policy.data &&
    policy.data.machine_permissions === undefined &&
    policy.data.machine_default_permission === undefined;
  const machines = edit.draft?.machine_permissions ?? policy.data?.machine_permissions;
  return {
    data: policy.data,
    legacy,
    machines,
    defaultAccess:
      edit.draft?.machine_default_permission ?? policy.data?.machine_default_permission ?? 'write',
    current: () =>
      edit.pending()?.machine_permissions ?? client.getQueryData<Agent>(key)?.machine_permissions,
    saving: !!edit.draft,
    isError: policy.isError || edit.failed,
    loading: policy.isFetching && !edit.draft,
    save: (next: Machines) => edit.save({ ...edit.pending(), machine_permissions: next }),
    setDefault: (access: DefaultAccess) =>
      edit.save({ ...edit.pending(), machine_default_permission: access }),
  };
}
