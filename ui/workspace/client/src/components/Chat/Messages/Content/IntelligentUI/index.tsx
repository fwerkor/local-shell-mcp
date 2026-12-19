import React, { useMemo } from 'react';
import { useRecoilValue } from 'recoil';
import { useMessageContext } from '~/Providers';
import { useLocalize } from '~/hooks';
import store from '~/store';
import Chart, { DataTable } from './Chart';
import { Controls, Quiz } from './Controls';
import type { Widget } from './schema';
import { parseWidget } from './schema';

function Summary({ spec }: { spec: Widget }) {
  const t = useLocalize();
  if (spec.type === 'chart') return <DataTable spec={spec} />;
  if (spec.type === 'quiz')
    return (
      <>
        <div>{spec.options.join(' · ')}</div>
        <div>
          {t('com_iui_answer')}: {spec.answer} — {spec.explanation}
        </div>
      </>
    );
  return (
    <>
      {spec.fields.map((f, i) => (
        <div key={i}>
          {spec.results && String.fromCharCode(65 + i) + ' · '}
          {f.label}
          {f.type === 'choice' && ' — ' + f.options.join(' / ')}
          {f.type === 'slider' &&
            ' — ' + f.value + ' ' + (f.unit ?? '') + ' (' + f.min + '–' + f.max + ')'}
        </div>
      ))}
      {spec.results?.map((r, i) => (
        <div key={i}>
          {r.label} = {r.formula} {r.unit}
        </div>
      ))}
    </>
  );
}

export default function IntelligentUI({ source }: { source: string }) {
  const t = useLocalize();
  const enabled = useRecoilValue(store.intelligentUI);
  const { isSubmitting, isLatestMessage, messageId } = useMessageContext();
  const spec = useMemo(() => parseWidget(source), [source]);
  if (!spec) {
    if (isSubmitting && isLatestMessage) {
      return (
        <div
          role="status"
          className="my-3 rounded-xl bg-surface-secondary p-4 text-sm text-text-secondary motion-safe:animate-pulse"
        >
          {t('com_iui_loading')}
        </div>
      );
    }
    return (
      <pre className="max-h-64 overflow-auto whitespace-pre-wrap">
        <code>{source}</code>
      </pre>
    );
  }
  return (
    <section
      key={messageId + source}
      aria-label={spec.title}
      className="not-prose my-4 flex min-w-0 flex-col gap-4 rounded-2xl border border-border-light bg-surface-primary p-4 text-sm text-text-primary shadow-sm [overflow-wrap:anywhere] sm:p-5"
    >
      <div>
        <div className="text-base font-semibold">{spec.title}</div>
        {spec.description && <div className="mt-1 text-text-secondary">{spec.description}</div>}
      </div>
      {!enabled ? (
        <Summary spec={spec} />
      ) : spec.type === 'chart' ? (
        <Chart spec={spec} />
      ) : spec.type === 'quiz' ? (
        <Quiz spec={spec} />
      ) : (
        <Controls spec={spec} />
      )}
    </section>
  );
}
