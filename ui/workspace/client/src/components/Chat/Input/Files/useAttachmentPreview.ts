import { useEffect, useState } from 'react';
import { apiBaseUrl, request } from 'librechat-data-provider';
import { toAbsoluteFilePath } from '~/utils';
import {
  isProtectedPreviewUrl,
  readAttachmentImage,
} from '~/components/Chat/Messages/Content/attachmentImage';

export type AttachmentPreview = { url?: string; failed: boolean };

type Fetched = { source: string; url?: string; failed: boolean };

/**
 * Resolve a preview source that may point at a bearer-protected controller
 * download.
 *
 * A browser image request cannot carry the workspace bearer token, so an
 * `<img src="/api/files/download/…">` thumbnail silently answers 401 and the
 * file row renders an empty box. Message attachments already avoid that by
 * fetching the bytes with `authenticatedFetch` and using an object URL; this
 * applies the same path to every other preview. Unprotected sources resolve
 * synchronously so an ordinary preview never flashes.
 */
export function useAttachmentPreview(source: string | undefined): AttachmentPreview {
  const [fetched, setFetched] = useState<Fetched | null>(null);
  const absolute = source ? toAbsoluteFilePath(source, apiBaseUrl()) : '';
  const endpoint = toAbsoluteFilePath('/api/files/download/', apiBaseUrl());
  const needsToken = isProtectedPreviewUrl(absolute, endpoint, window.location.href);

  useEffect(() => {
    if (!absolute || !needsToken) {
      return;
    }
    const controller = new AbortController();
    let objectUrl: string | undefined;
    request
      .authenticatedFetch(absolute, { signal: controller.signal, redirect: 'error' })
      .then(readAttachmentImage)
      .then((blob) => {
        if (controller.signal.aborted) {
          return;
        }
        objectUrl = URL.createObjectURL(blob);
        setFetched({ source: absolute, url: objectUrl, failed: false });
      })
      .catch(() => {
        if (!controller.signal.aborted) {
          setFetched({ source: absolute, failed: true });
        }
      });
    return () => {
      controller.abort();
      if (objectUrl) {
        URL.revokeObjectURL(objectUrl);
      }
    };
  }, [absolute, needsToken]);

  if (!absolute) {
    return { failed: false };
  }
  if (!needsToken) {
    return { url: absolute, failed: false };
  }
  if (fetched?.source === absolute) {
    return { url: fetched.url, failed: fetched.failed };
  }
  return { failed: false };
}
