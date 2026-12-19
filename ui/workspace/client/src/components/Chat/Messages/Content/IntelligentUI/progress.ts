import { MAX_STATE } from './sandbox';

// Keep progress on this browser. Do not attach it to prompts or shared links.
export function progressKey(
  owner: string | undefined,
  conversation: string | null | undefined,
  message: string,
  part: number,
  slot: string,
  source: string,
) {
  if (!owner || !conversation || !message) return null;
  // Version edited widgets independently without putting their HTML in storage keys.
  let version = 0;
  for (let i = 0; i < source.length; i++)
    version = (Math.imul(version, 31) + source.charCodeAt(i)) | 0;
  return JSON.stringify([owner, conversation, message, part, slot, source.length, version]);
}

const storageKey = 'lsm.inline-apps.v1';

function records(): [string, string][] {
  const parsed = JSON.parse(localStorage.getItem(storageKey) ?? '[]');
  return Array.isArray(parsed)
    ? parsed.filter(
        (row) =>
          Array.isArray(row) &&
          typeof row[0] === 'string' &&
          typeof row[1] === 'string' &&
          row[1].length <= MAX_STATE,
      )
    : [];
}

export function readProgress(key: string | null) {
  try {
    return key ? (records().find(([id]) => id === key)?.[1] ?? null) : null;
  } catch {
    return null;
  }
}

export function saveProgress(key: string | null, value: string | null) {
  if (!key || (value !== null && value.length > MAX_STATE)) return;
  try {
    const rows = records().filter(([id]) => id !== key);
    if (value !== null) rows.unshift([key, value]);
    localStorage.setItem(storageKey, JSON.stringify(rows.slice(0, 64)));
  } catch {
    // Private browsing and full storage must not interrupt the interaction.
  }
}
