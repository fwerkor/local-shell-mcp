import { render, screen, waitFor } from '@testing-library/react';
import ImageViewResult from './ImageViewResult';
import { fetchImageViewBlob } from './imageViewResult';

jest.mock('@librechat/client', () => ({
  Spinner: () => <div data-testid="spinner" />,
}));
jest.mock('~/hooks', () => ({
  useLocalize: () => (key: string) => key,
}));
jest.mock('./Image', () => ({
  __esModule: true,
  default: ({ imagePath, altText }: { imagePath: string; altText: string }) => (
    <img src={imagePath} alt={altText} />
  ),
}));
jest.mock('./ToolOutput', () => ({
  OutputRenderer: ({ text }: { text: string }) => <pre>{text}</pre>,
}));
jest.mock('./imageViewResult', () => ({
  ...jest.requireActual('./imageViewResult'),
  fetchImageViewBlob: jest.fn(),
}));

const fetchBlob = jest.mocked(fetchImageViewBlob);
const successOutput =
  '/tmp/ui_table_R.png (image/png, 22405 bytes)\n{"ok":true,"path":"/tmp/ui_table_R.png","bytes":22405,"mime_type":"image/png"}';

beforeEach(() => {
  fetchBlob.mockReset();
  Object.defineProperty(URL, 'createObjectURL', {
    configurable: true,
    value: jest.fn(() => 'blob:http://localhost:3080/image-view'),
  });
  Object.defineProperty(URL, 'revokeObjectURL', {
    configurable: true,
    value: jest.fn(),
  });
});

describe('ImageViewResult', () => {
  it('shows the existing spinner while the image is loading', () => {
    fetchBlob.mockReturnValue(new Promise(() => {}));
    render(<ImageViewResult input='{"path":"/tmp/ui_table_R.png"}' output={successOutput} />);
    expect(screen.getByTestId('spinner')).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveAttribute('aria-busy', 'true');
    expect(screen.queryByText(/22405 bytes/)).not.toBeInTheDocument();
  });

  it('shows the image and hides the text result when the file can still be fetched', async () => {
    fetchBlob.mockResolvedValueOnce(new Blob(['png'], { type: 'image/png' }));
    render(<ImageViewResult input='{"path":"/tmp/ui_table_R.png"}' output={successOutput} />);
    const image = await screen.findByRole('img', { name: 'ui_table_R.png' });
    expect(image).toHaveAttribute('src', 'blob:http://localhost:3080/image-view');
    expect(screen.queryByText(/22405 bytes/)).not.toBeInTheDocument();
    expect(screen.queryByTestId('spinner')).not.toBeInTheDocument();
  });

  it('shows the current text result when the image can no longer be fetched', async () => {
    fetchBlob.mockRejectedValueOnce(new Error('missing'));
    render(<ImageViewResult input='{"path":"/tmp/ui_table_R.png"}' output={successOutput} />);
    await waitFor(() => expect(screen.getByText(/22405 bytes/)).toBeInTheDocument());
    expect(screen.queryByRole('img')).not.toBeInTheDocument();
  });

  it('shows the text result immediately when the tool call failed', () => {
    const failed = 'Unable to view image: FileNotFoundError: missing';
    render(<ImageViewResult input='{"path":"/tmp/missing.png"}' output={failed} />);
    expect(screen.getByText(failed)).toBeInTheDocument();
    expect(fetchBlob).not.toHaveBeenCalled();
  });
});
