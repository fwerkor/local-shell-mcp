import { useEffect, useState } from 'react';
import { useRecoilState } from 'recoil';
import { atomWithServerPreference } from '~/store/utils';
import { useLocalize } from '~/hooks';

export const DEFAULT_MODEL_MAX_RETRIES = 30;
export const MAX_MODEL_RETRIES = 100;

export function normalizeModelMaxRetries(value: number): number {
  return Number.isInteger(value) && value >= 0 && value <= MAX_MODEL_RETRIES
    ? value
    : DEFAULT_MODEL_MAX_RETRIES;
}

const retriesAtom = atomWithServerPreference<number>(
  'modelMaxRetries',
  DEFAULT_MODEL_MAX_RETRIES,
  normalizeModelMaxRetries,
);

export default function ModelRetrySetting() {
  const localize = useLocalize();
  const [savedRetries, setSavedRetries] = useRecoilState(retriesAtom);
  const [draft, setDraft] = useState(String(savedRetries));

  useEffect(() => setDraft(String(savedRetries)), [savedRetries]);

  const save = () => {
    if (!/^\d+$/.test(draft)) {
      setDraft(String(savedRetries));
      return;
    }
    const value = Number(draft);
    if (value > MAX_MODEL_RETRIES) {
      setDraft(String(savedRetries));
      return;
    }
    setSavedRetries(value);
    setDraft(String(value));
  };

  return (
    <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between sm:gap-4">
      <div>
        <label htmlFor="model-max-retries">{localize('com_lsm_model_max_retries')}</label>
        <p id="model-max-retries-description" className="mt-1 text-xs text-text-secondary">
          {localize('com_lsm_model_max_retries_description', {
            default: DEFAULT_MODEL_MAX_RETRIES,
            maximum: MAX_MODEL_RETRIES,
          })}
        </p>
      </div>
      <input
        id="model-max-retries"
        type="number"
        inputMode="numeric"
        min={0}
        max={MAX_MODEL_RETRIES}
        step={1}
        value={draft}
        aria-describedby="model-max-retries-description"
        onChange={(event) => setDraft(event.target.value)}
        onBlur={save}
        onKeyDown={(event) => {
          if (event.key === 'Enter') {
            event.preventDefault();
            save();
            event.currentTarget.blur();
          }
        }}
        className="w-full shrink-0 rounded-lg border border-border-medium bg-surface-primary px-3 py-2 text-sm text-text-primary sm:w-28"
      />
    </div>
  );
}
