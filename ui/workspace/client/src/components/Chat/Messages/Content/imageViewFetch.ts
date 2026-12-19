import { apiBaseUrl, endpoint, request, write } from 'librechat-data-provider';

/** Matches `MAX_VIEW_IMAGE_BYTES` in the native image_view tool. */
export const MAX_IMAGE_VIEW_BYTES = 20 * 1024 * 1024;

const IMAGE_VIEW_TOOLS = new Set(['image_view', 'view_image']);

export function isImageViewTool(name: string | undefined): boolean {
  return typeof name === 'string' && IMAGE_VIEW_TOOLS.has(name);
}

function parseObject(value: string): Record<string, unknown> | null {
  try {
    const parsed: unknown = JSON.parse(value);
    if (typeof parsed === 'object' && parsed !== null && !Array.isArray(parsed)) {
      return parsed as Record<string, unknown>;
    }
  } catch {
    // Tool args/results are not always a single JSON object.
  }
  return null;
}

function stringField(record: Record<string, unknown> | null, key: string): string {
  const value = record?.[key];
  return typeof value === 'string' ? value : '';
}

function jsonTail(output: string): Record<string, unknown> | null {
  const start = output.indexOf('{');
  if (start < 0) {
    return null;
  }
  return parseObject(output.slice(start));
}

/** True when the stored image_view result reports a successful view. */
export function imageViewSucceeded(output: string): boolean {
  const trimmed = output.trim();
  if (!trimmed || trimmed.startsWith('Unable to view image:')) {
    return false;
  }
  const metadata = jsonTail(trimmed);
  if (metadata && metadata.ok === false) {
    return false;
  }
  if (metadata && metadata.ok === true) {
    return true;
  }
  return /\([^,\n]+, \d+ bytes\)/.test(trimmed.split('\n', 1)[0] ?? '');
}

export function imageViewTarget(
  input: string,
  output?: string | null,
): { path: string; machine: string } | null {
  const args = parseObject(input);
  const metadata = output ? jsonTail(output) : null;
  const path =
    stringField(args, 'path') ||
    stringField(metadata, 'path') ||
    (output?.trim().match(/^(.+?) \([^,\n]+, \d+ bytes\)/)?.[1] ?? '');
  if (!path) {
    return null;
  }
  const machine = stringField(args, 'machine') || stringField(metadata, 'machine') || 'local';
  return { path, machine };
}

function detectImageMime(header: Uint8Array): string | null {
  if (
    header.length >= 8 &&
    header[0] === 0x89 &&
    header[1] === 0x50 &&
    header[2] === 0x4e &&
    header[3] === 0x47
  ) {
    return 'image/png';
  }
  if (header.length >= 3 && header[0] === 0xff && header[1] === 0xd8 && header[2] === 0xff) {
    return 'image/jpeg';
  }
  if (
    header.length >= 6 &&
    header[0] === 0x47 &&
    header[1] === 0x49 &&
    header[2] === 0x46 &&
    header[3] === 0x38 &&
    (header[4] === 0x37 || header[4] === 0x39) &&
    header[5] === 0x61
  ) {
    return 'image/gif';
  }
  if (
    header.length >= 12 &&
    header[0] === 0x52 &&
    header[1] === 0x49 &&
    header[2] === 0x46 &&
    header[3] === 0x46 &&
    header[8] === 0x57 &&
    header[9] === 0x45 &&
    header[10] === 0x42 &&
    header[11] === 0x50
  ) {
    return 'image/webp';
  }
  return null;
}

function downloadRoute(ticket: { token?: string; url?: string }): string {
  const route = ticket.token
    ? 'files/download/' + encodeURIComponent(ticket.token)
    : String(ticket.url || '').replace(/^\/api\/ui\//, '');
  if (!route.startsWith('files/download/')) {
    throw new Error('Invalid download ticket');
  }
  return route;
}

/** Fetch the current image_view file. Throws when the file can no longer be read. */
export async function fetchImageViewBlob(
  path: string,
  machine: string,
  signal?: AbortSignal,
): Promise<Blob> {
  const ticket = await write<{ token?: string; url?: string }>('files/download-ticket', {
    machine,
    path,
  });
  if (signal?.aborted) {
    throw new DOMException('Aborted', 'AbortError');
  }
  const response = await request.authenticatedFetch(
    apiBaseUrl() + endpoint + '/' + downloadRoute(ticket),
    { signal, redirect: 'error' },
  );
  if (!response.ok) {
    throw new Error(`Image download failed: ${response.status}`);
  }
  const buffer = await response.arrayBuffer();
  if (buffer.byteLength <= 0 || buffer.byteLength > MAX_IMAGE_VIEW_BYTES) {
    throw new Error('Image is empty or exceeds the view limit');
  }
  const mime = detectImageMime(new Uint8Array(buffer, 0, Math.min(16, buffer.byteLength)));
  if (!mime) {
    throw new Error('Downloaded file is not a supported image');
  }
  return new Blob([buffer], { type: mime });
}
