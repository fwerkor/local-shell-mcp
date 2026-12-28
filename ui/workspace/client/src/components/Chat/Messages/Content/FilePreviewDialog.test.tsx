import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { TFile } from 'librechat-data-provider';
import FilePreviewDialog from './FilePreviewDialog';

const mockPreviewBlob = jest.fn();
const mockDownload = jest.fn();
const mockSharedDownload = jest.fn();
const mockRetry = jest.fn();
let mockFileMap: Record<string, { llmDeliveryPath?: TFile['llmDeliveryPath'] }> = {};
let mockShareId: string | undefined;

jest.mock('recoil', () => ({ useRecoilValue: () => ({ id: 'local-user' }) }));
jest.mock('@librechat/client', () => ({
  Button: (props: React.ButtonHTMLAttributes<HTMLButtonElement>) => <button {...props} />,
  OGDialog: ({ children }: { children: React.ReactNode }) => children,
  OGDialogContent: ({ children }: { children: React.ReactNode }) => (
    <div role="dialog">{children}</div>
  ),
  OGDialogTitle: ({ children }: { children: React.ReactNode }) => <h2>{children}</h2>,
  OGDialogDescription: ({ children }: { children: React.ReactNode }) => <p>{children}</p>,
}));
jest.mock('~/data-provider', () => ({
  useFilePreview: () => ({ data: { text: 'extracted text', status: 'ready' }, refetch: mockRetry }),
  useFilePreviewBlob: () => ({ refetch: mockPreviewBlob }),
  useFileDownload: () => ({ refetch: mockDownload }),
  useSharedFileDownload: () => ({ refetch: mockSharedDownload }),
}));
jest.mock('~/Providers', () => ({
  useShareContext: () => ({ shareId: mockShareId }),
  useFileMapContext: () => mockFileMap,
}));
jest.mock('~/hooks', () => ({
  useLocalize: () => (key: string, args?: Record<string, unknown>) =>
    args?.pages ? `${key} ${args.pages}` : key,
}));
jest.mock('~/store', () => ({ user: 'user' }));
jest.mock('~/components/Messages/Content/CopyButton', () => () => null);
jest.mock('~/utils', () => ({
  getDownloadFilename: (name: string) => name,
  sortPagesByRelevance: (pages: number[]) => pages,
  logger: { error: jest.fn() },
  triggerDownload: jest.fn(),
}));
jest.mock('./PDFPreview', () => ({ file, onError }: { file: Blob; onError: () => void }) => {
  return (
    <>
      <div data-testid="pdf-preview" data-size={file.size} />
      <button onClick={onError}>{'trigger parse error'}</button>
    </>
  );
});

function renderDialog(props: Partial<React.ComponentProps<typeof FilePreviewDialog>> = {}) {
  return render(
    <FilePreviewDialog
      open
      onOpenChange={jest.fn()}
      fileName="paper.pdf"
      fileId="pdf-id"
      fileType="application/pdf"
      fileSource="local"
      deliveryPath="text"
      fileSize={1024}
      {...props}
    />,
  );
}

beforeEach(() => {
  mockFileMap = {};
  mockShareId = undefined;
  mockPreviewBlob.mockResolvedValue({ data: new Blob(['%PDF-1.7'], { type: 'application/pdf' }) });
  mockDownload.mockResolvedValue({ data: new Blob(['original'], { type: 'application/pdf' }) });
  mockSharedDownload.mockResolvedValue({ data: new Blob(['shared'], { type: 'application/pdf' }) });
});

it('renders the original PDF when the model uses text delivery', async () => {
  renderDialog();
  expect(await screen.findByTestId('pdf-preview')).toHaveAttribute('data-size', '8');
  expect(mockPreviewBlob).toHaveBeenCalledTimes(1);
  expect(mockRetry).not.toHaveBeenCalled();
  expect(screen.queryByText('extracted text')).not.toBeInTheDocument();
  expect(screen.queryByText('com_ui_preview_unavailable')).not.toBeInTheDocument();
});

it('recognizes the PDF extension when text delivery changes its MIME type', async () => {
  mockFileMap = { 'pdf-id': { llmDeliveryPath: 'text' } };
  renderDialog({ fileType: 'text/plain', deliveryPath: undefined });
  expect(await screen.findByTestId('pdf-preview')).toBeInTheDocument();
  expect(screen.getByText('PDF · 1.0 KB')).toBeInTheDocument();
  expect(mockPreviewBlob).toHaveBeenCalledTimes(1);
});

it('offers retry and preserves shared downloads after a preview failure', async () => {
  mockShareId = 'share-id';
  mockPreviewBlob.mockRejectedValueOnce(new Error('network'));
  renderDialog();
  expect(await screen.findByText('com_ui_preview_failed')).toBeInTheDocument();
  expect(screen.queryByTestId('pdf-preview')).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'com_ui_retry' }));
  expect(await screen.findByTestId('pdf-preview')).toBeInTheDocument();
  expect(mockPreviewBlob).toHaveBeenCalledTimes(2);
  fireEvent.click(screen.getByRole('button', { name: 'com_ui_download paper.pdf' }));
  await waitFor(() => expect(mockSharedDownload).toHaveBeenCalledTimes(1));
});

it('surfaces PDF parse errors and can retry rendering', async () => {
  renderDialog();
  await screen.findByTestId('pdf-preview');
  fireEvent.click(screen.getByRole('button', { name: 'trigger parse error' }));
  expect(await screen.findByText('com_ui_preview_failed')).toBeInTheDocument();
});

it('retains extracted text for ordinary text attachments', async () => {
  renderDialog({ fileName: 'notes.txt', fileType: 'text/plain', deliveryPath: 'text' });
  expect(await screen.findByText('extracted text')).toBeInTheDocument();
  expect(mockPreviewBlob).not.toHaveBeenCalled();
});
