import { useState } from 'react';
import { Dialog, DialogPanel, DialogTitle } from '@headlessui/react';
import { request } from 'librechat-data-provider';
import useLocalize from '~/hooks/useLocalize';

type Method = { index: number; type: 'api' | 'oauth'; label: string; placeholder: string };
type Provider = { id: string; name: string; methods: Method[] };
type Question = { type: 'text' | 'password' | 'select'; key: string; message: string;
  placeholder: string; options?: { label: string; value: string; hint?: string }[] };
type Prompt = { complete?: boolean; question?: Question; invalid?: boolean };
const input = 'w-full rounded-lg border border-border-medium bg-surface-primary px-3 py-2 text-sm text-text-primary';
const button = 'rounded-lg border border-border-medium px-3 py-2 text-sm text-text-primary hover:bg-surface-secondary disabled:opacity-40';

export default function ProviderPluginDialog({ url, plugins, onClose, onSaved }: {
  url: string; plugins: string[]; onClose: () => void; onSaved: () => Promise<void>;
}) {
  const localize = useLocalize();
  const [plugin, setPlugin] = useState(plugins[0] ?? '');
  const [catalog, setCatalog] = useState<Provider[] | null>(null);
  const [provider, setProvider] = useState('');
  const [method, setMethod] = useState<number | null>(null);
  const [name, setName] = useState('');
  const [answers, setAnswers] = useState<Record<string, string>>({});
  const [prompt, setPrompt] = useState<Prompt | null>(null);
  const [answer, setAnswer] = useState('');
  const [key, setKey] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const selected = catalog?.find((item) => item.id === provider);
  const methods = selected?.methods.filter((item) => item.type === 'api') ?? [];
  const active = methods.find((item) => item.index === method);
  const question = prompt?.question;

  const run = async (action: () => Promise<void>) => {
    setBusy(true);
    setError('');
    try { await action(); }
    catch {
      // Do not display plugin errors containing credential material.
      setError(localize('com_ui_error_connection'));
    } finally { setBusy(false); }
  };
  const inspect = () => run(async () => {
    const found = await request.post(url, { action: 'inspect', plugin }) as { providers: Provider[] };
    const available = found.providers.filter((p) => p.methods.some((m) => m.type === 'api'));
    setCatalog(available);
    setProvider(available[0]?.id ?? '');
    setMethod(available[0]?.methods.find((m) => m.type === 'api')?.index ?? null);
    setName(available[0]?.name ?? '');
    setPrompt(null);
    setAnswers({});
    setAnswer('');
    setKey('');
  });
  const chooseProvider = (id: string) => {
    setProvider(id);
    const item = catalog?.find((p) => p.id === id);
    setName(item?.name ?? '');
    setMethod(item?.methods.find((m) => m.type === 'api')?.index ?? null);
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
      setAnswer(result.question?.options?.[0]?.value ?? '');
    }
  });
  const connect = () => run(async () => {
    await request.post(url, { action: 'connect', plugin, provider, method, name: name.trim(), answers, api_key: key });
    setAnswers({});
    setKey('');
    await onSaved();
  });

  return <Dialog open onClose={() => { if (!busy) onClose(); }} className="relative z-[60]">
    <div className="fixed inset-0 bg-black/50" aria-hidden="true" />
    <div className="fixed inset-0 flex items-center justify-center p-4">
      <DialogPanel className="max-h-full w-full max-w-xl space-y-4 overflow-y-auto rounded-xl border border-border-medium bg-surface-dialog p-5 text-sm text-text-primary shadow-xl">
        <DialogTitle className="font-semibold">OpenCode · {localize('com_lsm_channel_add')}</DialogTitle>
        <label className="block space-y-1"><span>OpenCode</span>
          <select className={input} disabled={busy || catalog !== null} value={plugin} onChange={(event) => setPlugin(event.target.value)}>
            {plugins.map((id) => <option key={id} value={id}>{id}</option>)}
          </select>
        </label>
        {catalog === null ? <button type="button" className={button} disabled={busy || !plugin} onClick={() => void inspect()}>{localize('com_ui_continue')}</button> :
          catalog.length === 0 ? <p role="status">{localize('com_ui_error_connection')}</p> : <>
            <label className="block space-y-1"><span>{localize('com_lsm_channel_provider')}</span>
              <select className={input} disabled={busy || prompt !== null} value={provider} onChange={(event) => chooseProvider(event.target.value)}>
                {catalog.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
              </select>
            </label>
            <label className="block space-y-1"><span>{localize('com_lsm_channel_key')}</span>
              <select className={input} disabled={busy || prompt !== null} value={method ?? ''} onChange={(event) => setMethod(Number(event.target.value))}>
                {methods.map((item) => <option key={item.index} value={item.index}>{item.label}</option>)}
              </select>
            </label>
            <label className="block space-y-1"><span>{localize('com_lsm_channel_name')}</span>
              <input className={input} disabled={busy} value={name} maxLength={64} onChange={(event) => setName(event.target.value)} />
            </label>
            {question && <label className="block space-y-1"><span>{question.message}</span>
              {question.type === 'select' ?
                <select className={input} value={answer} disabled={busy} onChange={(event) => setAnswer(event.target.value)}>
                  {question.options?.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
                </select> :
                <input className={input} disabled={busy} value={answer} autoComplete="off" placeholder={question.placeholder}
                  type={question.type === 'password' ? 'password' : 'text'} onChange={(event) => setAnswer(event.target.value)} />}
              {prompt?.invalid && <span role="alert" className="text-status-error">{localize('com_ui_error_connection')}</span>}
            </label>}
            {!prompt?.complete ? <button className={button} type="button" disabled={busy || method === null} onClick={() => void advance()}>{localize('com_ui_continue')}</button> :
              <label className="block space-y-1"><span>{active?.label}</span>
                <input className={input} type="password" autoComplete="new-password" disabled={busy} value={key} placeholder={active?.placeholder} onChange={(event) => setKey(event.target.value)} />
              </label>}
          </>}
        {error && <p role="alert" className="text-status-error">{error}</p>}
        <div className="flex justify-end gap-2">
          <button type="button" className={button} disabled={busy} onClick={onClose}>{localize('com_ui_cancel')}</button>
          {prompt?.complete && <button type="button" className={button} disabled={busy || !name.trim() || !key.trim()} onClick={() => void connect()}>{localize('com_lsm_channel_save')}</button>}
        </div>
      </DialogPanel>
    </div>
  </Dialog>;
}
