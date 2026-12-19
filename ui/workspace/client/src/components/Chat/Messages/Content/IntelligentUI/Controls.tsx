import React, { useState } from 'react';
import { CornerDownLeft, RotateCcw } from 'lucide-react';
import { useOptionalChatFormContext } from '~/Providers/ChatFormContext';
import { useLocalize } from '~/hooks';
import type { FormSpec, QuizSpec } from './schema';
import { calculate } from './schema';

const optionClass =
  'rounded-xl border border-border-light px-3 py-2 text-start hover:bg-surface-secondary aria-pressed:border-teal-600 aria-pressed:bg-teal-500/10';
const format = new Intl.NumberFormat(undefined, { maximumSignificantDigits: 10 });

export function Quiz({ spec }: { spec: QuizSpec }) {
  const t = useLocalize();
  const [selected, select] = useState('');
  const correct = selected === spec.answer;
  return (
    <>
      <div className="grid gap-2">
        {spec.options.map((option) => (
          <button
            key={option}
            type="button"
            aria-pressed={selected === option}
            className={optionClass}
            onClick={() => select(option)}
          >
            {option}
          </button>
        ))}
      </div>
      <div role="status">
        {selected && (
          <span className="font-medium">{correct ? t('com_iui_correct') : t('com_iui_retry')}</span>
        )}
        {correct && <div className="mt-1 text-text-secondary">{spec.explanation}</div>}
      </div>
    </>
  );
}

type Answer = string | string[] | number;
export function Controls({ spec }: { spec: FormSpec }) {
  const t = useLocalize();
  const composer = useOptionalChatFormContext();
  const initial = () =>
    spec.fields.map((f) => (f.type === 'slider' ? f.value : f.type === 'choice' ? [] : ''));
  const [answers, setAnswers] = useState<Answer[]>(initial);
  const update = (i: number, value: Answer) =>
    setAnswers((prev) => prev.map((a, j) => (i === j ? value : a)));
  const results = spec.results?.map((r) => {
    const n = calculate(r.formula, answers.map(Number));
    return { ...r, value: n === null ? '—' : format.format(n) + (r.unit ? ' ' + r.unit : '') };
  });
  const lines = spec.fields
    .map((field, i) => {
      const a = answers[i];
      const value = Array.isArray(a) ? a.join(', ') : String(a).trim();
      if (!value) return '';
      return (
        field.label + ': ' + value + (field.type === 'slider' && field.unit ? ' ' + field.unit : '')
      );
    })
    .filter(Boolean);

  function insert() {
    if (!composer) return;
    const draft = composer.getValues('text') ?? '';
    const summary = [
      spec.title,
      ...lines,
      ...(results ?? []).map((r) => r.label + ': ' + r.value),
    ].join('\n');
    composer.setValue('text', draft ? draft + '\n' + summary : summary, {
      shouldDirty: true,
      shouldValidate: true,
    });
  }
  return (
    <>
      {spec.fields.map((field, i) => {
        const value = answers[i];
        if (field.type === 'choice') {
          const selected = Array.isArray(value) ? value : [];
          return (
            <fieldset key={i} className="min-w-0">
              <legend className="mb-2 font-medium">{field.label}</legend>
              <div className="flex flex-wrap gap-2">
                {field.options.map((option) => (
                  <button
                    type="button"
                    key={option}
                    className={optionClass}
                    aria-pressed={selected.includes(option)}
                    onClick={() =>
                      update(
                        i,
                        selected.includes(option)
                          ? selected.filter((v) => v !== option)
                          : field.multiple
                            ? [...selected, option]
                            : [option],
                      )
                    }
                  >
                    {option}
                  </button>
                ))}
              </div>
            </fieldset>
          );
        }
        if (field.type === 'text')
          return (
            <label key={i} className="block font-medium">
              {field.label}
              <input
                autoComplete="off"
                type="text"
                maxLength={500}
                value={value}
                className="mt-2 w-full rounded-xl border border-border-light bg-transparent px-3 py-2 font-normal"
                onChange={(e) => update(i, e.target.value)}
              />
            </label>
          );
        return (
          <div key={i}>
            <div className="mb-1 flex justify-between gap-2">
              <span>{field.label}</span>
              <b className="tabular-nums">
                {value} {field.unit}
              </b>
            </div>
            <input
              type="range"
              aria-label={field.label}
              min={field.min}
              max={field.max}
              step={field.step}
              value={value}
              className="w-full accent-teal-600"
              onChange={(e) => update(i, e.target.valueAsNumber)}
            />
            <div className="flex justify-between text-xs text-text-secondary">
              <span>{field.min}</span>
              <span>{field.max}</span>
            </div>
          </div>
        );
      })}
      {results && (
        <div className="flex flex-wrap gap-2" aria-live="polite">
          {results.map((r, i) => (
            <div key={i} className="flex-1 rounded-xl bg-surface-secondary px-4 py-3">
              <div className="text-xs text-text-secondary">{r.label}</div>
              <output className="text-xl font-semibold tabular-nums">{r.value}</output>
            </div>
          ))}
        </div>
      )}
      <div className="flex items-center justify-between">
        <button
          type="button"
          onClick={() => setAnswers(initial())}
          aria-label={t('com_iui_reset')}
          title={t('com_iui_reset')}
          className="rounded-lg p-2 hover:bg-surface-secondary"
        >
          <RotateCcw size={16} />
        </button>
        {composer && (
          <button
            type="button"
            disabled={!lines.length}
            onClick={insert}
            className="flex items-center gap-2 rounded-full bg-text-primary px-4 py-2 text-surface-primary disabled:opacity-40"
          >
            {t('com_iui_insert')} <CornerDownLeft size={16} />
          </button>
        )}
      </div>
    </>
  );
}
