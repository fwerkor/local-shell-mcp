import { FileSources } from 'librechat-data-provider';
import { getPreviewKind } from './preview';

describe('getPreviewKind', () => {
  it('previews a PDF from its MIME type or filename', () => {
    expect(getPreviewKind('document', 'application/pdf')).toBe('pdf');
    expect(getPreviewKind('Paper.PDF')).toBe('pdf');
  });

  it('keeps the original PDF preview when model text delivery changes its MIME type', () => {
    expect(getPreviewKind('paper.pdf', 'text/plain')).toBe('pdf');
    expect(getPreviewKind('paper.pdf', 'application/octet-stream')).toBe('pdf');
  });

  it('does not treat a pasted text attachment with a PDF-like name as a PDF', () => {
    expect(getPreviewKind('notes.pdf', 'text/plain', FileSources.text)).toBe('text');
  });

  it('retains text previews and rejects unsupported binary files', () => {
    expect(getPreviewKind('notes.txt', 'text/plain')).toBe('text');
    expect(getPreviewKind('archive.zip', 'application/zip')).toBe(false);
    expect(getPreviewKind('image.png', 'image/png')).toBe(false);
  });
});
