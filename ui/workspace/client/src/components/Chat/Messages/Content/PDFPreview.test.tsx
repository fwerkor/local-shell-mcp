import { fireEvent, render, screen } from '@testing-library/react';
import PDFPreview from './PDFPreview';

const mockPage = jest.fn();
const mockDocumentLoad = jest.fn();
const mockRenderError = jest.fn();
const mockSourceError = jest.fn();

jest.mock('react-pdf', () => ({
  pdfjs: { GlobalWorkerOptions: {} },
  Document: ({ children, onLoadSuccess, onLoadError, onSourceError, onPassword }: any) => {
    mockDocumentLoad.mockImplementation(() => onLoadSuccess({ numPages: 3 }));
    mockSourceError.mockImplementation(onSourceError);
    return (
      <div>
        <button onClick={mockDocumentLoad}>{'load document'}</button>
        <button onClick={onLoadError}>{'document error'}</button>
        <button onClick={onPassword}>{'password error'}</button>
        {children}
      </div>
    );
  },
  Page: (props: any) => {
    mockPage(props);
    mockRenderError.mockImplementation(props.onRenderError);
    return <canvas data-testid="pdf-page" />;
  },
}));
jest.mock('pdfjs-dist/build/pdf.worker.min.mjs?url', () => '/pdf.worker.js', { virtual: true });
jest.mock('~/hooks', () => ({ useLocalize: () => (key: string) => key }));

Object.defineProperty(HTMLElement.prototype, 'clientWidth', {
  configurable: true,
  get: () => 800,
});
HTMLElement.prototype.scrollTo = jest.fn();
global.ResizeObserver = class {
  observe() {}
  disconnect() {}
  unobserve() {}
} as typeof ResizeObserver;

it('renders the current page with navigation and bounded zoom controls', () => {
  render(<PDFPreview file={new Blob(['pdf'])} onError={jest.fn()} />);
  fireEvent.click(screen.getByText('load document'));
  expect(screen.getByTestId('pdf-page')).toBeInTheDocument();
  expect(mockPage).toHaveBeenCalledWith(expect.objectContaining({ pageNumber: 1, scale: 1 }));
  fireEvent.click(screen.getByRole('button', { name: 'com_ui_next' }));
  expect(mockPage).toHaveBeenLastCalledWith(expect.objectContaining({ pageNumber: 2 }));
  expect(screen.getByText('com_ui_page 2 / 3')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'com_ui_prev' }));
  expect(screen.getByRole('button', { name: 'com_ui_prev' })).toBeDisabled();
  fireEvent.click(screen.getByRole('button', { name: 'com_ui_zoom_in' }));
  expect(mockPage).toHaveBeenLastCalledWith(expect.objectContaining({ scale: 1.25 }));
  expect(screen.getByText('125%')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'com_ui_zoom_out' }));
  expect(screen.getByText('100%')).toBeInTheDocument();
});

it('propagates document, source, password, and render errors for retry', () => {
  const onError = jest.fn();
  render(<PDFPreview file={new Blob(['pdf'])} onError={onError} />);
  fireEvent.click(screen.getByText('document error'));
  fireEvent.click(screen.getByText('password error'));
  mockSourceError();
  expect(onError).toHaveBeenCalledTimes(3);
  fireEvent.click(screen.getByText('load document'));
  mockRenderError();
  expect(onError).toHaveBeenCalledTimes(4);
});
