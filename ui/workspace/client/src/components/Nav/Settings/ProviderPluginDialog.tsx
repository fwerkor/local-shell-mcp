import { useEffect, useRef, useState } from 'react';
import { Dialog, DialogPanel, DialogTitle } from '@headlessui/react';
import { ArrowLeft, ExternalLink, LoaderCircle, Package, Plus, RefreshCw, X } from 'lucide-react';
import { request } from 'librechat-data-provider';
import useLocalize from '~/hooks/useLocalize';

type Method = { index: number; type: 'api' | 'oauth'; label: string; placeholder: string };
type Provider = { id: string; name: string; suggested_name?: string; methods: Method[] };
type Answer = string | string[];
type Question = { type: 'text' | 'password' | 'select' | 'multiselect'; key: string; message: string;
  placeholder: string; default?: Answer; optional?: boolean; options?: { label: string; value: string; hint?: string }[] };
type Prompt = { complete?: boolean; question?: Question; invalid?: boolean };
type Registry = { plugins: string[]; installed: Record<string, string> };
type Authorization = { flow: string; url: string; instructions: string; method: 'code' | 'auto' };
type Replacement = { name: string; plugin?: string };
const input = 'w-full rounded-lg border border-border-medium bg-surface-primary px-3 py-2 text-sm text-text-primary';
const primary = 'inline-flex items-center justify-center gap-2 rounded-lg bg-text-primary px-3 py-2 text-sm font-medium text-surface-primary hover:opacity-90 disabled:opacity-40';
const button = 'rounded-lg border border-border-medium px-3 py-2 text-sm text-text-primary hover:bg-surface-secondary disabled:opacity-40';

export default function ProviderPluginDialog({ url, replacement, channels = [], onClose, onSaved }: {
  url: string; replacement?: Replacement; channels?: { name: string; plugin: string }[]; onClose: () => void; onSaved: () => Promise<void>;
}) {
  const localize = useLocalize();
  const callbacks = useRef({ localize, onSaved });
  callbacks.current = { localize, onSaved };
  const [registry, setRegistry] = useState<Registry>({ plugins: [], installed: {} });
  const [loadingRegistry, setLoadingRegistry] = useState(true);
  const [plugin, setPlugin] = useState(replacement?.plugin ?? '');
  const [source, setSource] = useState('');
  const [catalog, setCatalog] = useState<Provider[] | null>(null);
  const [provider, setProvider] = useState('');
  const [method, setMethod] = useState<number | null>(null);
  const [name, setName] = useState(replacement?.name ?? '');
  const [answers, setAnswers] = useState<Record<string, Answer>>({});
  const [prompt, setPrompt] = useState<Prompt | null>(null);
  const [answer, setAnswer] = useState<Answer>('');
  const [key, setKey] = useState('');
  const [authorization, setAuthorization] = useState<Authorization | null>(null);
  const [exchanging, setExchanging] = useState(false);
  const [code, setCode] = useState('');
  const [submitted, setSubmitted] = useState(false);
  const [busy, setBusy] = useState(false);
  const [pending, setPending] = useState('');
  const [notice, setNotice] = useState('');
  const [confirmRemove, setConfirmRemove] = useState('');
  const [update, setUpdate] = useState<{ id: string; source: string } | null>(null);
  const [registryAttempt, setRegistryAttempt] = useState(0);
  const [registryFailed, setRegistryFailed] = useState(false);
  const [error, setError] = useState('');
  const selected = catalog?.find((item) => item.id === provider);
  const methods = selected?.methods ?? [];
  const active = methods.find((item) => item.index === method);
  const question = prompt?.question;

  useEffect(() => {
    let live = true;
    setLoadingRegistry(true);
    setRegistryFailed(false);
    setError('');
    request.get<Registry>(url).then((list) => {
      if (live) setRegistry(list);
    }).catch(() => { if (live) { setRegistryFailed(true); setError(callbacks.current.localize('com_ui_error_connection')); } }).finally(() => { if (live) setLoadingRegistry(false); });
    return () => { live = false; };
  }, [url, registryAttempt]);

  const run = async (action: () => Promise<void>, pendingId = '') => {
    setBusy(true);
    setPending(pendingId);
    setError('');
    setNotice('');
    try { await action(); }
    catch (reason) {
      const data = (reason as { response?: { data?: unknown } })?.response?.data;
      const detail = typeof data === 'string' ? data : (data as { detail?: unknown } | null)?.detail;
      if (detail === 'Reserved channel name; choose a different name (for example, OpenAI-Codex)') {
        setError(localize('com_lsm_channel_plugin_reserved_name'));
      } else if (detail === 'Channel name already exists') {
        setError(localize('com_lsm_channel_plugin_duplicate_name'));
      } else setError(typeof detail === 'string' && detail.trim() && detail.length <= 512 && !detail.trim().startsWith('<')
        ? detail : localize('com_ui_error_connection'));
    } finally { setBusy(false); setPending(''); }
  };
  const changePackage = (action: 'install' | 'update' | 'remove', id = '') => run(async () => {
    const list = await request.post(url, { action, plugin: id, ...(action === 'install' ? { source: source.trim() } : action === 'update' && update?.source.trim() ? { source: update.source.trim() } : {}) }) as Registry;
    setRegistry(list);
    setUpdate(null);
    if (action === 'install') setSource('');
    setConfirmRemove('');
    setNotice(localize(action === 'install' ? 'com_lsm_channel_plugin_installed_ok' : action === 'update' ? 'com_lsm_channel_plugin_updated_ok' : 'com_lsm_channel_plugin_removed_ok'));
  }, action === 'install' ? 'install' : id);
  const inspect = (id: string) => run(async () => {
    const found = await request.post(url, { action: 'inspect', plugin: id }) as { providers: Provider[] };
    setPlugin(id);
    const available = found.providers.filter((p) => p.methods.length > 0);
    setCatalog(available);
    setProvider(available[0]?.id ?? '');
    setMethod(available[0]?.methods[0]?.index ?? null);
    setName(replacement?.name ?? available[0]?.suggested_name ?? available[0]?.name ?? '');
    setPrompt(null);
    setAnswers({});
    setAnswer('');
    setKey('');
  }, id);
  const chooseProvider = (id: string) => {
    setProvider(id);
    const item = catalog?.find((p) => p.id === id);
    setName(replacement?.name ?? item?.suggested_name ?? item?.name ?? '');
    setMethod(item?.methods[0]?.index ?? null);
    setPrompt(null);
    setAnswers({});
    setAnswer('');
    setKey('');
  };
  const patPrompt = ['qoder', 'qoder-cn'].includes(provider) && active?.type === 'oauth' && question?.type === 'password' && question.key === 'pat';
  const authorize = async (values: Record<string, Answer>, exchange = false) => {
    const flow = await request.post(url, { action: 'authorize', plugin, provider, method,
      name: name.trim(), answers: values, replace: Boolean(replacement) }) as Authorization;
    setExchanging(exchange && flow.method === 'auto');
    setAuthorization(flow);
    setCode('');
    setSubmitted(false);
    setAnswers({});
    setAnswer('');
  };
  const advance = () => run(async () => {
    const next = question ? { ...answers, [question.key]: answer } : {};
    const result = await request.post(url, { action: 'prompt', plugin, provider, method, answers: next }) as Prompt;
    if (patPrompt && result.complete && !result.invalid) {
      await authorize(next, true);
      return;
    }
    setPrompt(result);
    if (!result.invalid) {
      setAnswers(next);
      setAnswer(result.question?.default ?? (result.question?.type === 'multiselect' ? [] : result.question?.options?.[0]?.value ?? ''));
    }
  });
  const connect = () => run(async () => {
    const params = { plugin, provider, method, name: name.trim(), answers, replace: Boolean(replacement) };
    if (active?.type === 'oauth') {
      await authorize(answers);
    } else {
      await request.post(url, { action: 'connect', ...params, api_key: key });
      setAnswers({});
      setKey('');
      await onSaved();
    }
  });
  const submitCode = () => run(async () => {
    await request.post(url, { action: 'code', flow: authorization?.flow, code });
    setCode('');
    setSubmitted(true);
  });
  const close = () => {
    if (busy) return;
    if (authorization) void request.post(url, { action: 'cancel', flow: authorization.flow }).catch(() => {});
    onClose();
  };

  useEffect(() => {
    if (!authorization) return;
    let live = true;
    let timer: number | undefined;
    const end = (message: string) => {
      setAuthorization(null);
      setPrompt(null);
      setAnswers({});
      setCode('');
      setError(message);
    };
    let failures = 0;
    const poll = async () => {
      try {
        const value = await request.post(url, { action: 'status', flow: authorization.flow }) as { state: string; error?: string };
        if (!live) return;
        if (failures) setError('');
        failures = 0;
        if (value.state === 'connected') {
          await callbacks.current.onSaved();
          return;
        }
        if (value.state !== 'pending') {
          const t = callbacks.current.localize;
          const message = value.error === 'pat_rejected' ? t('com_lsm_channel_pat_rejected')
            : value.error === 'pat_profile' ? t('com_lsm_channel_pat_profile')
            : value.error === 'pat_exchange' ? t('com_lsm_channel_pat_exchange')
            : value.error === 'callback' ? t('com_lsm_channel_oauth_callback_failed')
            : value.error === 'discovery' ? t('com_lsm_channel_oauth_discovery_failed')
            : value.error === 'save' ? t('com_lsm_channel_oauth_save_failed')
            : value.error === 'timeout' ? t('com_lsm_channel_oauth_flow_expired')
            : t('com_lsm_channel_oauth_ended');
          end(message);
          return;
        }
        timer = window.setTimeout(() => void poll(), 1000);
      } catch (reason) {
        if (!live) return;
        const status = (reason as { response?: { status?: number } })?.response?.status;
        if (status === 410) {
          end(callbacks.current.localize('com_lsm_channel_oauth_flow_expired'));
          return;
        }
        if (status === 400 || status === 401 || status === 403) {
          end(callbacks.current.localize('com_ui_error_connection'));
          return;
        }
        failures += 1;
        setError(callbacks.current.localize('com_lsm_channel_oauth_poll_failed'));
        timer = window.setTimeout(() => void poll(), Math.min(failures * 1000, 5000));
      }
    };
    void poll();
    return () => { live = false; if (timer != null) window.clearTimeout(timer); };
  }, [authorization, url]);

  return <Dialog open onClose={close} className="relative z-[60]">
    <div className="fixed inset-0 bg-black/50" aria-hidden="true" />
    <div className="fixed inset-0 flex items-center justify-center p-2 sm:p-4">
      <DialogPanel className="flex max-h-full w-full max-w-2xl flex-col overflow-hidden rounded-xl border border-border-medium bg-surface-dialog text-sm text-text-primary shadow-xl">
        <header className="flex shrink-0 items-center justify-between gap-3 border-b border-border-light px-5 py-4">
          <div className="min-w-0">
            <DialogTitle className="font-semibold">{replacement ? localize('com_lsm_channel_oauth_reauthorize') : localize('com_lsm_channel_plugin_manage')}</DialogTitle>
            <p className="mt-1 break-words text-xs text-text-secondary">{authorization ? localize('com_lsm_channel_plugin_step_auth') : catalog !== null ? localize('com_lsm_channel_plugin_step_config') : localize('com_lsm_channel_plugin_step_manage')}</p>
          </div>
          <button type="button" disabled={busy} onClick={close} aria-label={localize('com_ui_close')} className="rounded-lg p-1 text-text-secondary hover:bg-surface-secondary disabled:opacity-40"><X className="h-5 w-5" /></button>
        </header>
        <div className="min-h-0 flex-1 space-y-4 overflow-y-auto px-5 py-4">
        {!authorization && <>
          {catalog === null ? <>
            <section className="space-y-2">
              <div className="flex items-center justify-between gap-2">
                <h3 className="font-medium">{localize('com_lsm_channel_plugin_installed')} ({registry.plugins.length})</h3>
                <button type="button" className="rounded-lg p-1.5 text-text-secondary hover:bg-surface-secondary disabled:opacity-40" disabled={busy || loadingRegistry} title={localize('com_ui_refresh')} aria-label={localize('com_ui_refresh')} onClick={() => setRegistryAttempt((n) => n + 1)}><RefreshCw className={'h-4 w-4' + (loadingRegistry ? ' animate-spin' : '')} aria-hidden /></button>
              </div>
              {loadingRegistry ? <p role="status" className="flex items-center gap-2 text-text-secondary"><LoaderCircle className="h-4 w-4 animate-spin" />{localize('com_lsm_channel_loading')}</p> :
                registryFailed ? null : registry.plugins.length === 0 ? <p className="rounded-lg border border-dashed border-border-medium p-4 text-text-secondary">{localize('com_lsm_channel_plugin_empty')}</p> :
                <ul className="divide-y divide-border-light rounded-lg border border-border-light">
                  {[...registry.plugins].sort((a, b) => Number(b === replacement?.plugin) - Number(a === replacement?.plugin)).map((id) => {
                    const linked = channels.filter((channel) => channel.plugin === id);
                    const installed = registry.installed[id];
                    return <li key={id} aria-label={id} className="space-y-3 p-3">
                      <div className="flex items-start gap-3">
                        <Package className="mt-0.5 h-5 w-5 shrink-0 text-text-secondary" />
                        <div className="min-w-0 flex-1">
                          <p className="break-all font-medium">{id}</p>
                          {installed && installed !== id && <p className="break-all text-xs text-text-secondary">{installed}</p>}
                          <p className="mt-1 break-words text-xs text-text-secondary">{linked.length ? localize('com_lsm_channel_plugin_linked', { names: linked.map((channel) => channel.name).join(', ') }) : localize('com_lsm_channel_plugin_unlinked')}</p>
                        </div>
                        {busy && pending === id && <LoaderCircle role="status" aria-label={localize('com_lsm_channel_loading')} className="h-4 w-4 shrink-0 animate-spin" />}
                      </div>
                      <div className="flex flex-wrap items-center gap-2">
                        <button type="button" className={primary} disabled={busy} onClick={() => void inspect(id)}>{replacement ? localize('com_ui_continue') : localize('com_lsm_channel_plugin_connect')}</button>
                        {installed && !replacement && update?.id !== id && confirmRemove !== id && <>
                          <button type="button" className={button} disabled={busy} onClick={() => { setConfirmRemove(''); setUpdate({ id, source: installed }); }}>{localize('com_ui_update')}</button>
                          <button type="button" className={button + ' text-status-error'} disabled={busy || linked.length > 0} onClick={() => { setUpdate(null); setConfirmRemove(id); }}>{localize('com_ui_delete')}</button>
                        </>}
                      </div>
                      {update?.id === id && <div className="space-y-2 rounded-lg bg-surface-secondary p-3">
                        <label className="block space-y-1"><span>{localize('com_lsm_channel_plugin_update_source')}</span>
                          <input className={input} autoComplete="off" disabled={busy} value={update.source} onChange={(event) => setUpdate({ id, source: event.target.value })} />
                        </label>
                        <div className="flex flex-wrap gap-2">
                          <button type="button" className={primary} disabled={busy || !update.source.trim()} onClick={() => void changePackage('update', id)}>{localize('com_ui_update')}</button>
                          <button type="button" className={button} disabled={busy} onClick={() => setUpdate(null)}>{localize('com_ui_cancel')}</button>
                        </div>
                      </div>}
                      {confirmRemove === id && <div className="space-y-2 rounded-lg bg-surface-secondary p-3">
                        <p>{localize('com_lsm_channel_plugin_remove_confirm', { name: id })}</p>
                        <div className="flex flex-wrap gap-2">
                          <button type="button" className={button + ' text-status-error'} disabled={busy} onClick={() => void changePackage('remove', id)}>{localize('com_lsm_channel_confirm_delete')}</button>
                          <button type="button" className={button} disabled={busy} onClick={() => setConfirmRemove('')}>{localize('com_ui_cancel')}</button>
                        </div>
                      </div>}
                    </li>;
                  })}
                </ul>}
            </section>
            <section className="space-y-3 rounded-lg border border-border-light p-4">
              <h3 className="flex items-center gap-2 font-medium"><Plus className="h-4 w-4" />{localize('com_lsm_channel_plugin_install')}</h3>
              <p className="text-xs text-text-secondary">{localize('com_lsm_channel_plugin_help')}</p>
              <div className="flex flex-wrap gap-3">
                <a className="inline-flex items-center gap-1 underline" href="https://opencode.ai/docs/ecosystem/" target="_blank" rel="noreferrer">OpenCode ecosystem <ExternalLink className="h-3 w-3" /></a>
                <a className="inline-flex items-center gap-1 underline" href="https://github.com/magpie-community/plugins" target="_blank" rel="noreferrer">Magpie plugins <ExternalLink className="h-3 w-3" /></a>
              </div>
              <label className="block space-y-1"><span>npm / Git / {localize('com_ui_file')}</span>
                <input className={input} autoComplete="off" disabled={busy} value={source} onChange={(event) => setSource(event.target.value)} placeholder="package@version" />
              </label>
              <p className="text-xs text-text-secondary">{localize('com_lsm_channel_plugin_trust')}</p>
              <button type="button" className={primary} disabled={busy || loadingRegistry || registryFailed || !source.trim()} onClick={() => void changePackage('install')}>
                {pending === 'install' && <LoaderCircle className="h-4 w-4 animate-spin" />}{localize('com_lsm_channel_plugin_install')}
              </button>
            </section>
          </> : <div className="flex items-center gap-2 rounded-lg bg-surface-secondary p-3"><Package className="h-4 w-4 shrink-0" /><span className="min-w-0 break-all font-medium">{plugin}</span></div>}
          {catalog !== null && (catalog.length === 0 ? <p role="status">{localize('com_lsm_channel_plugin_no_providers')}</p> : <>
            <label className="block space-y-1"><span>{localize('com_lsm_channel_provider')}</span>
              <select className={input} disabled={busy || prompt !== null} value={provider} onChange={(event) => chooseProvider(event.target.value)}>
                {catalog.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
              </select>
            </label>
            <label className="block space-y-1"><span>{localize('com_lsm_channel_oauth_authorization')}</span>
              <select className={input} disabled={busy || prompt !== null} value={method ?? ''} onChange={(event) => setMethod(Number(event.target.value))}>
                {methods.map((item) => <option key={item.index} value={item.index}>{item.label}</option>)}
              </select>
            </label>
            <label className="block space-y-1"><span>{localize('com_lsm_channel_name')}</span>
              <input className={input} disabled={busy || Boolean(replacement)} value={name} autoComplete="off" maxLength={64} onChange={(event) => setName(event.target.value)} />
            </label>
            {question && <label className="block space-y-1"><span>{question.message}</span>
              {question.type === 'multiselect' ?
                <select multiple className={input} value={Array.isArray(answer) ? answer : []} disabled={busy}
                  onChange={(event) => setAnswer(Array.from(event.target.selectedOptions, (option) => option.value))}>
                  {question.options?.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
                </select> : question.type === 'select' ?
                <select className={input} value={typeof answer === 'string' ? answer : ''} disabled={busy} onChange={(event) => setAnswer(event.target.value)}>
                  {question.options?.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
                </select> :
                <input className={input} disabled={busy} value={typeof answer === 'string' ? answer : ''} autoComplete={question.type === 'password' ? 'new-password' : 'off'} placeholder={question.placeholder}
                  type={question.type === 'password' ? 'password' : 'text'} onChange={(event) => setAnswer(event.target.value)} />}
              {prompt?.invalid && <span role="alert" className="text-status-error">{localize('com_ui_error_connection')}</span>}
            </label>}
            {prompt?.complete && active?.type === 'api' && <label className="block space-y-1"><span>{active.label}</span>
                <input className={input} type="password" autoComplete="new-password" disabled={busy} value={key} placeholder={active.placeholder} onChange={(event) => setKey(event.target.value)} />
              </label>}
          </>)}
        </>}
        {authorization && exchanging && <p role="status">{localize('com_lsm_channel_saving')}</p>}
        {authorization && !exchanging && <>
          <p className="whitespace-pre-wrap break-words rounded-lg bg-surface-secondary p-4">{authorization.instructions}</p>
          <a className={primary + " w-fit"} href={authorization.url} target="_blank" rel="noreferrer">{localize('com_lsm_channel_oauth_reopen')} <ExternalLink className="h-4 w-4" /></a>
          {authorization.method === 'code' && !submitted ? <>
            <label className="block space-y-1"><span>{localize('com_lsm_channel_plugin_code')}</span>
              <input className={input} type="text" autoComplete="off" autoCapitalize="none" spellCheck={false} value={code} disabled={busy} onChange={(event) => setCode(event.target.value)} />
            </label>
            <button type="button" className={button} disabled={busy || !code.trim()} onClick={() => void submitCode()}>{localize('com_lsm_channel_oauth_complete')}</button>
          </> : <p role="status" className="flex items-center gap-2"><LoaderCircle className="h-4 w-4 animate-spin" />{localize('com_lsm_channel_oauth_waiting')}</p>}
        </>}
        </div>
        {notice && <p role="status" className="shrink-0 break-words border-t border-border-light bg-surface-secondary px-5 py-3">{notice}</p>}
        {error && <p role="alert" className="max-h-24 shrink-0 overflow-y-auto break-words border-t border-border-light px-5 py-3 text-status-error">{error}</p>}
        <footer className="flex shrink-0 flex-wrap items-center justify-end gap-2 border-t border-border-light px-5 py-3">
          {busy && <p role="status" className="mr-auto flex items-center gap-2 text-text-secondary"><LoaderCircle className="h-4 w-4 animate-spin" />{localize('com_lsm_channel_loading')}</p>}
          <button type="button" className={button} disabled={busy} onClick={close}>{localize('com_ui_cancel')}</button>
          {catalog !== null && !authorization && <button type="button" className={button} disabled={busy} onClick={() => { setCatalog(null); setPrompt(null); setAnswers({}); setKey(''); setError(''); setNotice(''); }}><span className="inline-flex items-center gap-1"><ArrowLeft className="h-4 w-4" />{localize('com_ui_back')}</span></button>}
          {!authorization && catalog !== null && catalog.length > 0 && !prompt?.complete && <button type="button" className={primary} disabled={busy || method === null || (patPrompt && (!name.trim() || !String(answer).trim()))} onClick={() => void advance()}>{patPrompt ? localize('com_lsm_channel_oauth_connect') : localize('com_ui_continue')}</button>}
          {!authorization && prompt?.complete && <button type="button" className={primary} disabled={busy || !name.trim() || (active?.type === 'api' && !key.trim())} onClick={() => void connect()}>{active?.type === 'oauth' ? localize('com_lsm_channel_oauth_start') : localize('com_lsm_channel_save')}</button>}
        </footer>
      </DialogPanel>
    </div>
  </Dialog>;
}
