import React, { useEffect, useMemo, useRef, useState } from 'react';
import { Code2, Eye, Maximize2, Minimize2, Play, RotateCcw, Square } from 'lucide-react';
import { useRecoilValue } from 'recoil';
import { useMessageContext } from '~/Providers';
import { useOptionalChatFormContext } from '~/Providers/ChatFormContext';
import { useLocalize } from '~/hooks';
import { serverPreferences } from '~/store/serverPreferences';
import store from '~/store';
import { progressKey, readProgress, saveProgress } from './progress';
import { frameDocument, MAX_SOURCE, MAX_DRAFT, MAX_STATE } from './sandbox';

type AppProps = { source: string; title?: string; phase: string; slot: string };
type FrameProps = {
  source: string;
  run: boolean;
  title: string;
  storage: string | null;
  expanded: boolean;
  onDraft: (value: string) => void;
  onError: (value: string) => void;
};

function Frame({ source, run, title, storage, expanded, onDraft, onError }: FrameProps) {
  const [doc] = useState(frameDocument);
  const [height, setHeight] = useState(180);
  const port = useRef<MessagePort | null>(null);
  const connected = useRef(false);
  const latestSource = useRef(source);
  const pending = useRef<number | null>(null);
  function send() {
    pending.current = null;
    port.current?.postMessage({
      source: latestSource.current,
      run,
      dark: document.documentElement.classList.contains('dark'),
      saved: run ? readProgress(storage) : null,
    });
  }

  function connect(event: React.SyntheticEvent<HTMLIFrameElement>) {
    const target = event.currentTarget.contentWindow;
    if (!target) return;
    // Never send progress or a new port to a document that replaced the frame.
    if (connected.current) {
      port.current?.close();
      onError(title);
      return;
    }
    connected.current = true;
    const channel = new MessageChannel();
    port.current = channel.port1;
    channel.port1.onmessage = ({ data }) => {
      if (!data || typeof data !== 'object') return;
      const { kind, value } = data;
      if (kind === 'height' && Number.isFinite(value)) {
        setHeight(Math.max(72, Math.min(760, Math.ceil(value))));
      } else if (run && typeof value === 'string') {
        if (kind === 'save' && value.length <= MAX_STATE) saveProgress(storage, value);
        if (kind === 'draft' && value.length <= MAX_DRAFT) onDraft(value);
        if (kind === 'error') onError(value.slice(0, 300) || title);
      }
    };
    target.postMessage('lsm:inline', '*', [channel.port2]);
    send();
  }

  useEffect(
    () => () => {
      port.current?.close();
      if (pending.current !== null) window.clearTimeout(pending.current);
    },
    [],
  );
  useEffect(() => {
    latestSource.current = source;
    // Continuous token streams must still update the static preview.
    if (!run && port.current && pending.current === null)
      pending.current = window.setTimeout(send, 120);
  }, [source, run]);

  return (
    <iframe
      title={title}
      sandbox="allow-scripts"
      referrerPolicy="no-referrer"
      allow="camera 'none'; microphone 'none'; geolocation 'none'; clipboard-read 'none'; clipboard-write 'none'; payment 'none'; display-capture 'none'"
      loading="lazy"
      srcDoc={doc}
      onLoad={connect}
      tabIndex={run ? 0 : -1}
      className="block w-full border-0"
      style={{ height: expanded ? '75dvh' : height }}
    />
  );
}

const button =
  'rounded-lg p-2 text-text-secondary hover:bg-surface-secondary hover:text-text-primary';
export default function IntelligentUI({ source, title, phase, slot }: AppProps) {
  const t = useLocalize();
  const enabled = useRecoilValue(store.intelligentUI);
  const { conversationId, messageId, partIndex, isSubmitting, isLatestMessage } =
    useMessageContext();
  const composer = useOptionalChatFormContext();
  const [code, setCode] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [stopped, setStopped] = useState(false);
  const [restart, setRestart] = useState(0);
  const [draft, setDraft] = useState('');
  const [error, setError] = useState('');
  const label = title || t('com_nav_intelligent_ui');
  const ready = phase === 'ready';
  const partial = !ready && isSubmitting && isLatestMessage;
  const tooLarge = source.length > MAX_SOURCE;
  const interactive = enabled && Boolean(composer) && ready && !tooLarge;
  const run = interactive && !stopped;
  const owner = serverPreferences.accountId;
  const storage = useMemo(
    () =>
      interactive
        ? progressKey(owner, conversationId, messageId, partIndex ?? 0, slot, source)
        : null,
    [interactive, owner, conversationId, messageId, partIndex, slot, source],
  );

  useEffect(() => {
    setError('');
    setDraft('');
  }, [storage, interactive]);

  function reset() {
    saveProgress(storage, null);
    setRestart((v) => v + 1);
    setError('');
    setDraft('');
    setStopped(false);
    setCode(false);
  }

  function insert() {
    if (!composer || !draft) return;
    const previous = composer.getValues('text') ?? '';
    composer.setValue('text', previous ? previous + '\n' + draft : draft, {
      shouldDirty: true,
      shouldValidate: true,
    });
    setDraft('');
  }

  const sourceView = (
    <pre className="max-h-96 overflow-auto whitespace-pre-wrap p-4 text-xs">
      <code>{source}</code>
    </pre>
  );
  if (tooLarge || (!ready && !partial)) return sourceView;

  return (
    <section
      aria-label={label}
      className="not-prose my-4 min-w-0 overflow-hidden rounded-2xl border border-border-light bg-surface-primary text-sm text-text-primary shadow-sm"
    >
      <header className="flex items-center gap-1 border-b border-border-light px-2 py-1">
        <span className="min-w-0 flex-1 truncate ps-2 font-medium" title={label}>
          {label}
        </span>
        {partial && (
          <span role="status" className="truncate text-xs text-text-secondary">
            {t('com_iui_loading')}
          </span>
        )}
        {interactive && (
          <>
            <button
              type="button"
              className={button}
              title={t('com_ui_reset')}
              aria-label={t('com_ui_reset')}
              onClick={reset}
            >
              <RotateCcw size={16} />
            </button>
            <button
              type="button"
              className={button}
              title={t(stopped ? 'com_ui_run_code' : 'com_ui_stop')}
              aria-label={t(stopped ? 'com_ui_run_code' : 'com_ui_stop')}
              onClick={() => {
                setStopped(!stopped);
                setError('');
                setDraft('');
                setCode(false);
              }}
            >
              {stopped ? <Play size={16} /> : <Square size={15} />}
            </button>
          </>
        )}
        {ready && (
          <>
            <button
              type="button"
              className={button}
              title={t(code ? 'com_ui_preview' : 'com_ui_code')}
              aria-label={t(code ? 'com_ui_preview' : 'com_ui_code')}
              onClick={() => setCode(!code)}
            >
              {code ? <Eye size={16} /> : <Code2 size={16} />}
            </button>
            {!code && (
              <button
                type="button"
                className={button}
                title={t(expanded ? 'com_ui_collapse' : 'com_ui_expand')}
                aria-label={t(expanded ? 'com_ui_collapse' : 'com_ui_expand')}
                onClick={() => setExpanded(!expanded)}
              >
                {expanded ? <Minimize2 size={16} /> : <Maximize2 size={16} />}
              </button>
            )}
          </>
        )}
      </header>
      {code && sourceView}
      {!error && (
        <div hidden={code}>
          <Frame
            key={JSON.stringify([run, storage, restart, ready ? source : null])}
            run={run}
            source={source}
            expanded={expanded}
            title={label}
            storage={storage}
            onError={setError}
            onDraft={setDraft}
          />
        </div>
      )}
      {error && !code && (
        <div role="alert" className="p-4">
          <b>{t('com_ui_error')}</b> {error}
        </div>
      )}
      {run && draft && !error && !code && (
        <div className="border-t border-border-light p-3">
          <div dir="auto" className="mb-2 max-h-32 overflow-auto whitespace-pre-wrap break-words">
            {draft}
          </div>
          <button
            type="button"
            className="rounded-full bg-text-primary px-4 py-2 text-surface-primary"
            onClick={insert}
          >
            {t('com_iui_insert')}
          </button>
          <button type="button" className={button} onClick={() => setDraft('')}>
            {t('com_ui_close')}
          </button>
        </div>
      )}
    </section>
  );
}
