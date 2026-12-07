import { useCallback, useEffect, useRef, useState } from 'react';
import { Dialog, DialogPanel, DialogTitle } from '@headlessui/react';
import { request } from 'librechat-data-provider';
import useLocalize from '~/hooks/useLocalize';

type Method = { index: number; type: 'api' | 'oauth'; label: string; placeholder: string };
type Provider = { id: string; name: string; methods: Method[] };
type Answer = string | string[];
type Question = { type: 'text' | 'password' | 'select' | 'multiselect'; key: string; message: string;
  placeholder: string; default?: Answer; optional?: boolean; options?: { label: string; value: string; hint?: string }[] };
type Prompt = { complete?: boolean; question?: Question; invalid?: boolean };
type Registry = { plugins: string[]; installed: Record<string, string> };
type Authorization = { flow: string; url: string; instructions: string; method: 'code' | 'auto' };
type Replacement = { name: string; plugin?: string };
const input = 'w-full rounded-lg border border-border-medium bg-surface-primary px-3 py-2 text-sm text-text-primary';
const button = 'rounded-lg border border-border-medium px-3 py-2 text-sm text-text-primary hover:bg-surface-secondary disabled:opacity-40';

export default function ProviderPluginDialog({ url, replacement, onClose, onSaved }: {
  url: string; replacement?: Replacement; onClose: () => void; onSaved: () => Promise<void>;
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
  const [code, setCode] = useState('');
  const [submitted, setSubmitted] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const selected = catalog?.find((item) => item.id === provider);
  const methods = selected?.methods ?? [];
  const active = methods.find((item) => item.index === method);
  const question = prompt?.question;

  const setList = useCallback((list: Registry, preferred?: string) => {
    setRegistry(list);
    setPlugin((old) => preferred ?? (list.plugins.includes(old) ? old : list.plugins[0] ?? ''));
  }, []);

  useEffect(() => {
    let live = true;
    request.get<Registry>(url).then((list) => {
      if (live) setList(list);
    }).catch(() => { if (live) setError(callbacks.current.localize('com_ui_error_connection')); }).finally(() => { if (live) setLoadingRegistry(false); });
    return () => { live = false; };
  }, [url, setList]);

  const run = async (action: () => Promise<void>) => {
    setBusy(true);
    setError('');
    try { await action(); }
    catch {
      setError(localize('com_ui_error_connection'));
    } finally { setBusy(false); }
  };
  const changePackage = (action: 'install' | 'update' | 'remove') => run(async () => {
    const list = await request.post(url, { action, plugin, ...(source.trim() ? { source: source.trim() } : {}) }) as Registry & { plugin?: string };
    setList(list, list.plugin);
    setSource('');
  });
  const inspect = () => run(async () => {
    const found = await request.post(url, { action: 'inspect', plugin }) as { providers: Provider[] };
    const available = found.providers.filter((p) => p.methods.length > 0);
    setCatalog(available);
    setProvider(available[0]?.id ?? '');
    setMethod(available[0]?.methods[0]?.index ?? null);
    setName(replacement?.name ?? available[0]?.name ?? '');
    setPrompt(null);
    setAnswers({});
    setAnswer('');
    setKey('');
  });
  const chooseProvider = (id: string) => {
    setProvider(id);
    const item = catalog?.find((p) => p.id === id);
    setName(replacement?.name ?? item?.name ?? '');
    setMethod(item?.methods[0]?.index ?? null);
    setPrompt(null);
    setAnswers({});
    setAnswer('');
    setKey('');
  };
  const advance = () => run(async () => {
    const next = question ? { ...answers, [question.key]: answer } : {};
    const result = await request.post(url, { action: 'prompt', plugin, provider, method, answers: next }) as Prompt;
    setPrompt(result);
    if (!result.invalid) {
      setAnswers(next);
      setAnswer(result.question?.default ?? (result.question?.type === 'multiselect' ? [] : result.question?.options?.[0]?.value ?? ''));
    }
  });
  const connect = () => run(async () => {
    const params = { plugin, provider, method, name: name.trim(), answers, replace: Boolean(replacement) };
    if (active?.type === 'oauth') {
      const flow = await request.post(url, { action: 'authorize', ...params }) as Authorization;
      setAuthorization(flow);
      setCode('');
      setSubmitted(false);
      setAnswers({});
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
    const poll = async () => {
      try {
        const value = await request.post(url, { action: 'status', flow: authorization.flow }) as { state: string };
        if (!live) return;
        if (value.state === 'connected') {
          await callbacks.current.onSaved();
          return;
        }
        if (value.state !== 'pending') throw new Error('Sign-in ended');
        timer = window.setTimeout(() => void poll(), 1000);
      } catch {
        if (live) {
          setAuthorization(null);
          setPrompt(null);
          setAnswers({});
          setError(callbacks.current.localize('com_lsm_channel_oauth_ended'));
        }
      }
    };
    void poll();
    return () => { live = false; if (timer != null) window.clearTimeout(timer); };
  }, [authorization, url]);

  return <Dialog open onClose={close} className="relative z-[60]">
    <div className="fixed inset-0 bg-black/50" aria-hidden="true" />
    <div className="fixed inset-0 flex items-center justify-center p-4">
      <DialogPanel className="max-h-full w-full max-w-xl space-y-4 overflow-y-auto rounded-xl border border-border-medium bg-surface-dialog p-5 text-sm text-text-primary shadow-xl">
        <DialogTitle className="font-semibold">{replacement ? localize('com_lsm_channel_oauth_reauthorize') : localize('com_lsm_channel_plugin_entry')}</DialogTitle>
        {!authorization && <>
          {catalog === null && <div className="space-y-2 text-sm text-text-secondary">
            <p>{localize('com_lsm_channel_plugin_help')}</p>
            <div className="flex flex-wrap gap-3">
              <a className="underline" href="https://opencode.ai/docs/ecosystem/" target="_blank" rel="noreferrer">OpenCode ecosystem</a>
              <a className="underline" href="https://github.com/magpie-community/plugins" target="_blank" rel="noreferrer">Magpie plugins</a>
            </div>
          </div>}
          {registry.plugins.length > 0 ? <label className="block space-y-1"><span>{localize('com_lsm_channel_plugin_installed')}</span>
            <select className={input} disabled={busy || catalog !== null} value={plugin} onChange={(event) => setPlugin(event.target.value)}>
              {registry.plugins.map((id) => <option key={id} value={id}>{registry.installed[id] ?? id}</option>)}
            </select>
          </label> : !loadingRegistry && !error && <p role="status" className="text-text-secondary">{localize('com_lsm_channel_plugin_empty')}</p>}
          {catalog === null && <>
            <label className="block space-y-1"><span>npm / Git / {localize('com_ui_file')}</span>
              <input className={input} disabled={busy} value={source} autoComplete="off" onChange={(event) => setSource(event.target.value)} placeholder="package@version" />
            </label>
            <p className="text-xs text-text-secondary">{localize('com_lsm_channel_plugin_trust')}</p>
            <div className="flex flex-wrap gap-2">
              <button type="button" className={button} disabled={busy || loadingRegistry || !source.trim()} onClick={() => void changePackage('install')}>{localize('com_lsm_channel_plugin_install')}</button>
              {registry.installed[plugin] && <>
                <button type="button" className={button} disabled={busy} onClick={() => void changePackage('update')}>{localize('com_ui_update')}</button>
                <button type="button" className={button} disabled={busy} onClick={() => void changePackage('remove')}>{localize('com_ui_delete')}</button>
              </>}
              {plugin && <button type="button" className={button} disabled={busy || loadingRegistry} onClick={() => void inspect()}>{localize('com_ui_continue')}</button>}
            </div>
          </>}
          {catalog !== null && (catalog.length === 0 ? <p role="status">{localize('com_ui_error_connection')}</p> : <>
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
            {!prompt?.complete ? <button className={button} type="button" disabled={busy || method === null} onClick={() => void advance()}>{localize('com_ui_continue')}</button> :
              active?.type === 'api' && <label className="block space-y-1"><span>{active.label}</span>
                <input className={input} type="password" autoComplete="new-password" disabled={busy} value={key} placeholder={active.placeholder} onChange={(event) => setKey(event.target.value)} />
              </label>}
          </>)}
        </>}
        {authorization && <>
          <p className="whitespace-pre-wrap break-words">{authorization.instructions}</p>
          <a className="block underline" href={authorization.url} target="_blank" rel="noreferrer">{localize('com_lsm_channel_oauth_reopen')}</a>
          {authorization.method === 'code' && !submitted ? <>
            <label className="block space-y-1"><span>{localize('com_lsm_channel_plugin_code')}</span>
              <input className={input} type="text" autoComplete="off" autoCapitalize="none" spellCheck={false} value={code} disabled={busy} onChange={(event) => setCode(event.target.value)} />
            </label>
            <button type="button" className={button} disabled={busy || !code.trim()} onClick={() => void submitCode()}>{localize('com_lsm_channel_oauth_complete')}</button>
          </> : <p role="status">{localize('com_lsm_channel_oauth_waiting')}</p>}
        </>}
        {error && <p role="alert" className="text-status-error">{error}</p>}
        <div className="flex justify-end gap-2">
          <button type="button" className={button} disabled={busy} onClick={close}>{localize('com_ui_cancel')}</button>
          {catalog !== null && !authorization && <button type="button" className={button} disabled={busy} onClick={() => { setCatalog(null); setPrompt(null); setAnswers({}); setKey(''); }}>{localize('com_ui_back')}</button>}
          {!authorization && prompt?.complete && <button type="button" className={button} disabled={busy || !name.trim() || (active?.type === 'api' && !key.trim())} onClick={() => void connect()}>{active?.type === 'oauth' ? localize('com_lsm_channel_oauth_start') : localize('com_lsm_channel_save')}</button>}
        </div>
      </DialogPanel>
    </div>
  </Dialog>;
}
