import React from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import { request } from 'librechat-data-provider';
import ImagePreview from './ImagePreview';

jest.mock('librechat-data-provider', () => ({
  apiBaseUrl: () => '',
  request: { authenticatedFetch: jest.fn() },
}));
jest.mock('@librechat/client', () => ({
  Button: ({ children, ...props }: any) => <button {...props}>{children}</button>,
}));
jest.mock('~/hooks', () => ({ useLocalize: () => (key: string) => key }));
jest.mock('~/utils', () => ({
  cn: (...values: string[]) => values.filter(Boolean).join(' '),
  toAbsoluteFilePath: (path: string) => path,
}));
jest.mock('./SourceIcon', () => ({
  __esModule: true,
  default: () => null,
}));

const fetchAttachment = jest.mocked(request.authenticatedFetch);
const createObjectURL = jest.fn(() => 'blob:http://localhost:3080/preview');
const revokeObjectURL = jest.fn();

beforeEach(() => {
  Object.defineProperty(URL, 'createObjectURL', { configurable: true, value: createObjectURL });
  Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, value: revokeObjectURL });
});

function imageResponse(): Response {
  return {
    ok: true,
    headers: { get: () => encodeURIComponent(JSON.stringify({ type: 'image/png' })) },
    blob: async () => new Blob(['image bytes']),
  } as unknown as Response;
}

describe('ImagePreview for protected controller attachments', () => {
  it('loads a protected thumbnail with an authenticated fetch instead of a bare img src', async () => {
    fetchAttachment.mockResolvedValueOnce(imageResponse());
    render(<ImagePreview url="/api/files/download/file-1" alt="shot.png" />);
    // No bare request can carry the bearer token, so nothing may render first.
    expect(screen.queryByRole('img')).toBeNull();
    await waitFor(() =>
      expect(screen.getByRole('button')).toHaveStyle({
        backgroundImage: 'url(blob:http://localhost:3080/preview)',
      }),
    );
    expect(fetchAttachment).toHaveBeenCalledWith(
      '/api/files/download/file-1',
      expect.objectContaining({ redirect: 'error' }),
    );
  });

  it('reports an authorization failure instead of rendering an empty box', async () => {
    fetchAttachment.mockResolvedValueOnce({
      ok: false,
      status: 401,
      headers: { get: () => null },
      blob: async () => new Blob([]),
    } as unknown as Response);
    render(<ImagePreview url="/api/files/download/file-2" alt="denied.png" />);
    await waitFor(() => expect(screen.getByRole('img', { name: /denied.png/ })).toBeInTheDocument());
    expect(screen.getByRole('button')).toBeDisabled();
  });

  it('keeps an unprotected preview synchronous and skips the bearer fetch', () => {
    render(<ImagePreview url="data:image/png;base64,AAAA" alt="inline.png" />);
    expect(fetchAttachment).not.toHaveBeenCalled();
    expect(screen.getByRole('button')).toHaveStyle({
      backgroundImage: 'url(data:image/png;base64,AAAA)',
    });
  });

  it('revokes the object URL on unmount', async () => {
    fetchAttachment.mockResolvedValueOnce(imageResponse());
    const { unmount } = render(<ImagePreview url="/api/files/download/file-3" alt="gone.png" />);
    await waitFor(() => expect(createObjectURL).toHaveBeenCalled());
    unmount();
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:http://localhost:3080/preview');
  });
});
