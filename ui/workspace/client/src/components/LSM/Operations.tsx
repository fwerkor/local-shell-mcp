import useLocalize from '~/hooks/useLocalize';
import { useEffect, useRef, useState, type FormEvent } from 'react';
import { Check, CheckCircle2, Copy, Pencil, Plus, RefreshCw, Search, Square, Trash2, X } from 'lucide-react';
import { asText, type RecordValue } from './api';
import { useControllerServices } from './hooks';
import { sessionActionConfirm, sessionLifecycleActions } from './sessionActions';
import { operationStatusClass, operationSummary } from './operationSummary';

type View = 'sessions' | 'remotes' | 'audit';
type Draft = { kind: 'invite' | 'session'; value: string } | { kind: 'rename'; machine: string; value: string };
type Invite = { name?: string; code: string; command: string; persistent_command?: string; powershell_command: string; powershell_persistent_command?: string; expires_at?: number };
const btn = 'rounded-lg border border-border-medium bg-surface-primary px-3 py-2 text-sm hover:bg-surface-hover disabled:opacity-40';
const iconBtn = 'inline-flex items-center justify-center rounded-lg border border-border-medium bg-surface-primary p-2 text-text-secondary hover:bg-surface-hover hover:text-text-primary disabled:opacity-40';
const block = 'rounded-xl border border-border-light bg-surface-primary p-4';
const row = 'w-full rounded-lg px-3 py-3 text-left text-sm transition-colors hover:bg-surface-hover';
const keyFor = (data: RecordValue, fallback: number) =>
  String(data.session_id || data.machine || data.name || data.id || data.job_id || fallback);
const labelFor = (data: RecordValue) => asText(data.name || data.label || data.session_id || data.machine || data.event || data.id);
function DetailSummary({ detail }: { detail: RecordValue | null }) {
  const summary = operationSummary(detail);
  if (!summary) return null;
  return <div className="mb-3 space-y-1 text-sm">
    {summary.status && <span className={'inline-block rounded-full border px-2 py-0.5 text-xs font-medium ' + operationStatusClass(summary.status)}>{summary.status}</span>}
    {summary.title && <p className="font-medium">{summary.title}</p>}
    {summary.note && <p className="text-text-secondary">{summary.note}</p>}
  </div>;
}
export default function Operations({ section }: { section: View }) {
  const localize = useLocalize();
  const { read, write } = useControllerServices();
  const [payload, setPayload] = useState<RecordValue | null>(null);
  const [error, setError] = useState('');
  const [selected, setSelected] = useState('');
  const requestVersion = useRef(0);
  const [remoteDetail, setRemoteDetail] = useState<RecordValue | null>(null);
  const [inspected, setInspected] = useState<{ id: string; revision: number; data: RecordValue } | null>(null);
  const [filter, setFilter] = useState('');
  const [busy, setBusy] = useState(false);
  const [invite, setInvite] = useState<Invite | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [copied, setCopied] = useState('');
  const copyTimer = useRef(0);
  const [refreshId, setRefreshId] = useState(0);
  const detail = section === 'remotes' ? remoteDetail :
    inspected?.id === selected && inspected.revision === refreshId ? inspected.data : null;

  useEffect(() => {
    if (!selected || section === 'remotes') return;
    let current = true;
    const path = section === 'sessions' ? 'logical-sessions/detail' : 'audit/detail';
    const params: Record<string, string> = section === 'sessions' ? { session_id: selected } : { id: selected };
    void read<RecordValue>(path, params).then(data => {
      if (current) { setInspected({ id: selected, revision: refreshId, data }); setError(''); }
    }).catch(e => {
      if (current) setError(String(e));
    });
    return () => { current = false; };
  }, [read, section, selected, refreshId]);

  const refresh = async () => {
    const version = ++requestVersion.current;
    setPayload(null);
    setBusy(true);
    try {
      const path = section === 'sessions' ? 'logical-sessions' : section;
      const data = await read<RecordValue>(path, section === 'audit' ? { limit: 150, search: filter } : {});
      if (requestVersion.current !== version) return;
      setPayload(data); setError('');
    } catch (e) {
      if (requestVersion.current === version) setError(String(e));
    } finally {
      if (requestVersion.current === version) setBusy(false);
    }
  };
  useEffect(() => { setDraft(null); setCopied(''); }, [section]);
  useEffect(() => {
    void refresh();
    return () => { ++requestVersion.current; };
  }, [section, refreshId]);
  useEffect(() => () => window.clearTimeout(copyTimer.current), []);
  const copyCommand = (command: string) => {
    const pending = navigator.clipboard?.writeText(command);
    if (!pending) return;
    void pending.then(() => {
      setCopied(command);
      window.clearTimeout(copyTimer.current);
      copyTimer.current = window.setTimeout(() => setCopied(''), 1600);
    }).catch((err: unknown) => setError(String(err)));
  };
  const act = async (path: string, data: RecordValue, clear = false) => {
    setBusy(true);
    try {
      const result = await write<RecordValue>(path, data);
      if (path === 'remotes' && typeof result.code === 'string' &&
          typeof result.command === 'string' && typeof result.powershell_command === 'string') {
        setInvite(result as Invite);
      }
      setError('');
      setDraft(null);
      if (clear) { setSelected(''); setRemoteDetail(null); setInspected(null); }
      setRefreshId(n => n + 1);
    } catch (e) {
      setError(String(e));
      if (path === 'logical-sessions/finish' || path === 'logical-sessions/cancel') {
        setInspected(null);
      }
    }
    finally { setBusy(false); }
  };
  const submitDraft = (event: FormEvent) => {
    event.preventDefault();
    const value = draft?.value.trim();
    if (!draft || !value || busy) return;
    if (draft.kind === 'invite') void act('remotes', { name: value });
    if (draft.kind === 'session') void act('logical-sessions/start', { label: value });
    if (draft.kind === 'rename' && draft.machine === selected) void act('remotes/rename', { machine: draft.machine, new_name: value }, true);
  };
  const sessionRows = (payload?.sessions as RecordValue[] | undefined) ?? [];
  const remoteRows = (payload?.machines as RecordValue[] | undefined) ?? [];
  const auditRows = (payload?.entries as RecordValue[] | undefined) ?? [];
  return <div className="space-y-4">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <div><h2 className="text-xl font-semibold">{section === 'sessions' ? localize('com_lsm_logical_sessions') : section === 'remotes' ? localize('com_lsm_remotes') : localize('com_lsm_audit_trail')}</h2>
        <p className="mt-1 text-sm text-text-secondary">
          {section === 'sessions' ? localize('com_lsm_track_and_control_logical_workloads') : section === 'remotes' ? localize('com_lsm_inspect_and_manage_connected_workers') : localize('com_lsm_inspect_controller_events_and_tool_calls')}
        </p>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        {section === 'remotes' && <button className={iconBtn} disabled={busy} title={localize('com_lsm_invite')} aria-label={localize('com_lsm_invite')} onClick={() => setDraft({ kind: 'invite', value: '' })}><Plus size={16} aria-hidden /></button>}
        {section === 'sessions' && <button className={iconBtn} disabled={busy} title={localize('com_lsm_new_session')} aria-label={localize('com_lsm_new_session')} onClick={() => setDraft({ kind: 'session', value: '' })}><Plus size={16} aria-hidden /></button>}
        <button className={iconBtn} disabled={busy} title={localize('com_lsm_refresh')} aria-label={localize('com_lsm_refresh')} onClick={() => setRefreshId(n => n + 1)}><RefreshCw size={16} className={busy ? 'animate-spin' : ''} aria-hidden /></button>
      </div>
    </div>
    {draft && draft.kind !== 'rename' && ((draft.kind === 'invite' && section === 'remotes') || (draft.kind === 'session' && section === 'sessions')) &&
      <form onSubmit={submitDraft} className="flex gap-2">
        <input autoFocus value={draft.value} onChange={e => setDraft({ ...draft, value: e.target.value })}
          onKeyDown={e => { if (e.key === 'Escape') { e.preventDefault(); setDraft(null); } }}
          aria-label={localize(draft.kind === 'invite' ? 'com_lsm_new_remote_invite_name' : 'com_lsm_session_label')}
          placeholder={localize(draft.kind === 'invite' ? 'com_lsm_new_remote_invite_name' : 'com_lsm_session_label')}
          className="min-w-0 flex-1 rounded-lg border border-border-medium bg-surface-primary px-3 py-2 text-sm" />
        <button type="submit" className={iconBtn} disabled={busy || !draft.value.trim()} title={localize(draft.kind === 'invite' ? 'com_lsm_invite' : 'com_lsm_new_session')} aria-label={localize(draft.kind === 'invite' ? 'com_lsm_invite' : 'com_lsm_new_session')}><Check size={16} aria-hidden /></button>
        <button type="button" className={iconBtn} title={localize('com_ui_cancel')} aria-label={localize('com_ui_cancel')} onClick={() => setDraft(null)}><X size={16} aria-hidden /></button>
      </form>}
    {section === 'remotes' && invite && <section className={block + ' space-y-3'} aria-label={localize('com_lsm_remote_enrollment')}>
      <div className="flex items-center justify-between gap-2">
        <h3 className="text-sm font-semibold">{localize('com_lsm_enroll')} {invite.name || localize('com_lsm_remote')} · {localize('com_lsm_invitation')} {invite.code}</h3>
        <button className={iconBtn} title={localize('com_lsm_dismiss')} aria-label={localize('com_lsm_dismiss')} onClick={() => setInvite(null)}><X size={16} aria-hidden /></button>
      </div>
      <p className="text-xs text-text-secondary">{localize('com_lsm_these_one_time_credentials_will_not_be_shown_again_copy_the_command_to_the_new_machine')}</p>
      {([['Linux / macOS', invite.command], ['Windows PowerShell', invite.powershell_command]] as const).map(([label, command]) =>
        <div key={label} className="space-y-1">
          <div className="flex items-center justify-between gap-2">
            <span className="text-xs font-medium">{label}</span>
            <button className={iconBtn} title={localize('com_lsm_copy_command')} aria-label={localize('com_lsm_copy_command')} onClick={() => copyCommand(command)}>{copied === command ? <Check size={16} className="text-status-success" aria-hidden /> : <Copy size={16} aria-hidden />}</button>
          </div>
          <pre className="overflow-auto rounded-lg bg-surface-primary-alt p-3 font-mono text-xs">{command}</pre>
        </div>)}
    </section>}
    {section === 'audit' && <form onSubmit={e => { e.preventDefault(); setRefreshId(n => n + 1); }} className="flex gap-2">
      <input value={filter} onChange={e => setFilter(e.target.value)} placeholder={localize('com_lsm_search_events')} aria-label={localize('com_lsm_search_audit')}
        className="min-w-0 flex-1 rounded-lg border border-border-medium bg-surface-primary px-3 py-2 text-sm" />
      <button className={iconBtn} type="submit" title={localize('com_lsm_search')} aria-label={localize('com_lsm_search')}><Search size={16} aria-hidden /></button>
    </form>}
    {error && <p role="alert" className="rounded-lg border border-status-error-border bg-status-error-subtle p-3 text-sm text-status-error">{error}</p>}
    <div className="grid min-h-52 gap-4 lg:grid-cols-[minmax(245px,0.8fr)_minmax(320px,1.2fr)]">
      <section className={block + ' max-h-[70vh] overflow-auto'}>
        <h3 className="mb-3 text-sm font-semibold">{section === 'sessions' ? localize('com_lsm_session_history') : section === 'remotes' ? localize('com_lsm_workers') : localize('com_lsm_events')}</h3>
        {(() => {
          const items = section === 'sessions' ? sessionRows : section === 'remotes' ? remoteRows : auditRows;
          if (!payload) return <p className="text-sm text-text-secondary">{localize('com_lsm_loading')}</p>;
          if (items.length === 0) return <p className="text-sm text-text-secondary">{localize('com_lsm_nothing_to_display')}</p>;
          return items.map((item, i) => {
            const id = keyFor(item, i);
            return <button key={id + i} className={row + (selected === id ? ' bg-surface-active-alt' : '')}
              onClick={() => {
                if (section === 'remotes') {
                  setRemoteDetail(item);
                  if (selected !== id && draft?.kind === 'rename') setDraft(null);
                } else if (selected !== id) setInspected(null);
                else setRefreshId(n => n + 1);
                setSelected(id);
              }}>
              <div className="flex items-center justify-between gap-2">
                <strong className="truncate font-medium">{labelFor(item)}</strong>
                <span className="shrink-0 text-xs text-text-secondary">{asText(item.status || item.severity || '')}</span>
              </div>
              <div className="mt-1 truncate text-xs text-text-secondary">
                {asText(item.machine || item.operation || item.objective || item.updated_at || item.created_at || '')}
              </div>
            </button>;
          });
        })()}
      </section>
      <section className={block + ' min-w-0'}>
        {!selected && <p className="py-8 text-center text-sm text-text-secondary">{localize('com_lsm_select_an_item_to_inspect_it')}</p>}
        {!!selected && section === 'sessions' && <>
          <div className="mb-3 flex flex-wrap items-center gap-2">
            <h3 className="mr-auto text-sm font-semibold">{localize('com_lsm_session_detail')}</h3>
            {sessionLifecycleActions(detail).map(action => <button key={action} className={btn} disabled={busy}
              onClick={() => { if (window.confirm(sessionActionConfirm(action, localize('com_lsm_finish'), localize('com_lsm_cancel'), localize('com_lsm_session')))) void act('logical-sessions/' + action, { session_id: selected }); }}>
              {action === 'finish' ? <CheckCircle2 size={15} className="mr-1 inline" /> : <Square size={15} className="mr-1 inline" />}{localize(action === 'finish' ? 'com_lsm_finish' : 'com_lsm_cancel')}
            </button>)}
          </div>
          <DetailSummary detail={detail} />
          <pre className="max-h-[58vh] overflow-auto whitespace-pre-wrap break-words rounded-lg bg-surface-primary-alt p-3 font-mono text-xs">{JSON.stringify(detail, null, 2)}</pre>
        </>}
        {!!selected && section === 'remotes' && <>
          <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
            <h3 className="text-sm font-semibold">{labelFor(detail || {})}</h3>
            <div className="flex gap-2">
              {draft?.kind === 'rename' && draft.machine === selected ? <form className="flex gap-1" onSubmit={submitDraft}>
                <input autoFocus value={draft.value} onChange={e => setDraft({ ...draft, value: e.target.value })}
                  onKeyDown={e => { if (e.key === 'Escape') { e.preventDefault(); setDraft(null); } }}
                  aria-label={localize('com_lsm_rename_worker')} placeholder={localize('com_lsm_rename_worker')}
                  className="w-40 rounded-lg border border-border-medium bg-surface-primary px-2 py-1 text-sm" />
                <button type="submit" className={iconBtn} disabled={busy || !draft.value.trim()} title={localize('com_lsm_rename')} aria-label={localize('com_lsm_rename')}><Check size={16} aria-hidden /></button>
                <button type="button" className={iconBtn} title={localize('com_ui_cancel')} aria-label={localize('com_ui_cancel')} onClick={() => setDraft(null)}><X size={16} aria-hidden /></button>
              </form> : <button className={iconBtn} disabled={busy} title={localize('com_lsm_rename')} aria-label={localize('com_lsm_rename')} onClick={() => setDraft({ kind: 'rename', machine: selected, value: '' })}><Pencil size={16} aria-hidden /></button>}
              <button className={btn} disabled={busy} aria-label={localize('com_lsm_revoke_this_worker')} onClick={() => { if (window.confirm(localize('com_lsm_revoke_this_worker'))) void act('remotes/revoke', { machine: selected }, true); }}>
                <Trash2 size={15} aria-hidden />
              </button>
            </div>
          </div>
          <DetailSummary detail={detail} />
          <pre className="max-h-[58vh] overflow-auto whitespace-pre-wrap break-words rounded-lg bg-surface-primary-alt p-3 font-mono text-xs">{JSON.stringify(detail, null, 2)}</pre>
        </>}
        {!!selected && section === 'audit' && <>
          <h3 className="mb-3 text-sm font-semibold">{localize('com_lsm_event_detail')}</h3>
          <DetailSummary detail={detail} />
          <pre className="max-h-[58vh] overflow-auto whitespace-pre-wrap break-words rounded-lg bg-surface-primary-alt p-3 font-mono text-xs">{JSON.stringify(detail, null, 2)}</pre>
        </>}
      </section>
    </div>
  </div>;
}
