import { useEffect, useRef, useState } from 'react';
import { ChevronLeft, ChevronRight, Minus, Plus } from 'lucide-react';
import { Document, Page, pdfjs } from 'react-pdf';
import { Button } from '@librechat/client';
import workerUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?url';
import { useLocalize } from '~/hooks';
import 'react-pdf/dist/Page/TextLayer.css';

pdfjs.GlobalWorkerOptions.workerSrc = workerUrl;
const documentOptions = { isEvalSupported: false };

export default function PDFPreview({ file, onError }: { file: Blob; onError: () => void }) {
  const localize = useLocalize();
  const viewport = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(0);
  const [numPages, setNumPages] = useState(0);
  const [page, setPage] = useState(1);
  const [zoom, setZoom] = useState(1);

  useEffect(() => {
    const element = viewport.current;
    if (!element) {
      return;
    }
    const measure = () => setWidth(element.clientWidth);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  const loading = (
    <div
      role="status"
      className="flex h-60 items-center justify-center text-sm text-text-secondary"
    >
      {localize('com_ui_loading')}
    </div>
  );
  return (
    <div className="overflow-hidden rounded-lg border border-border-light bg-surface-secondary">
      {numPages > 0 && (
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border-light bg-surface-primary px-2 py-1.5">
          <div className="flex items-center gap-1">
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className="size-8"
              disabled={page === 1}
              onClick={() => {
                setPage(page - 1);
                viewport.current?.scrollTo(0, 0);
              }}
              aria-label={localize('com_ui_prev')}
            >
              <ChevronLeft className="size-4" aria-hidden="true" />
            </Button>
            <output className="min-w-16 text-center text-xs text-text-secondary">
              {localize('com_ui_page')} {page} / {numPages}
            </output>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className="size-8"
              disabled={page === numPages}
              onClick={() => {
                setPage(page + 1);
                viewport.current?.scrollTo(0, 0);
              }}
              aria-label={localize('com_ui_next')}
            >
              <ChevronRight className="size-4" aria-hidden="true" />
            </Button>
          </div>
          <div className="flex items-center gap-1">
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className="size-8"
              disabled={zoom <= 0.75}
              onClick={() => setZoom(zoom - 0.25)}
              aria-label={localize('com_ui_zoom_out')}
            >
              <Minus className="size-4" aria-hidden="true" />
            </Button>
            <output className="min-w-10 text-center text-xs text-text-secondary">
              {zoom * 100}%
            </output>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className="size-8"
              disabled={zoom >= 2}
              onClick={() => setZoom(zoom + 0.25)}
              aria-label={localize('com_ui_zoom_in')}
            >
              <Plus className="size-4" aria-hidden="true" />
            </Button>
          </div>
        </div>
      )}
      <div ref={viewport} className="max-h-[65dvh] overflow-auto">
        <Document
          file={file}
          options={documentOptions}
          loading={loading}
          error={null}
          onLoadSuccess={({ numPages: count }) => setNumPages(count)}
          onLoadError={onError}
          onSourceError={onError}
          onPassword={onError}
        >
          {numPages > 0 && width > 16 && (
            <div className="mx-auto w-fit p-2">
              <Page
                pageNumber={page}
                width={width - 16}
                scale={zoom}
                devicePixelRatio={Math.min(window.devicePixelRatio || 1, 2)}
                renderAnnotationLayer={false}
                loading={loading}
                error={null}
                onLoadError={onError}
                onRenderError={onError}
                className="bg-white shadow-sm"
              />
            </div>
          )}
        </Document>
      </div>
    </div>
  );
}
