import { useEffect, useState } from 'react';
import { Spinner } from '@librechat/client';
import { useLocalize } from '~/hooks';
import Image from './Image';
import { OutputRenderer } from './ToolOutput';
import {
  fetchImageViewBlob,
  imageViewSucceeded,
  imageViewTarget,
} from './imageViewResult';

export default function ImageViewResult({
  input,
  output,
}: {
  input: string;
  output: string;
}) {
  const localize = useLocalize();
  const target = imageViewTarget(input, output);
  const path = target?.path ?? '';
  const machine = target?.machine ?? 'local';
  const canFetch = path.length > 0 && imageViewSucceeded(output);
  const [status, setStatus] = useState<'loading' | 'ready' | 'unavailable'>(
    canFetch ? 'loading' : 'unavailable',
  );
  const [imageUrl, setImageUrl] = useState<string>();
  const altText = path.split(/[\\/]/).pop() || path || 'image';

  useEffect(() => {
    if (!canFetch) {
      setStatus('unavailable');
      setImageUrl(undefined);
      return;
    }

    const controller = new AbortController();
    let objectUrl: string | undefined;
    setStatus('loading');
    setImageUrl(undefined);

    fetchImageViewBlob(path, machine, controller.signal)
      .then((blob) => {
        if (controller.signal.aborted) {
          return;
        }
        objectUrl = URL.createObjectURL(blob);
        setImageUrl(objectUrl);
        setStatus('ready');
      })
      .catch((error: unknown) => {
        if (
          controller.signal.aborted ||
          (error instanceof DOMException && error.name === 'AbortError')
        ) {
          return;
        }
        setStatus('unavailable');
      });

    return () => {
      controller.abort();
      if (objectUrl) {
        URL.revokeObjectURL(objectUrl);
      }
    };
  }, [canFetch, machine, path]);

  if (status === 'loading') {
    return (
      <div
        className="flex items-center justify-center py-6"
        role="status"
        aria-live="polite"
        aria-busy="true"
      >
        <Spinner className="text-text-secondary" />
        <span className="sr-only">{localize('com_ui_loading')}</span>
      </div>
    );
  }

  if (status === 'ready' && imageUrl) {
    return <Image imagePath={imageUrl} altText={altText} />;
  }

  return <OutputRenderer text={output} />;
}
