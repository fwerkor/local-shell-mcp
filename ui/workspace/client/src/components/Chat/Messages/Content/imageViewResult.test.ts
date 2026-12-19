import { request, write } from 'librechat-data-provider';
import {
  fetchImageViewBlob,
  imageViewSucceeded,
  imageViewTarget,
  isImageViewTool,
} from './imageViewResult';

jest.mock('librechat-data-provider', () => ({
  apiBaseUrl: () => '',
  endpoint: '/api/lsm/controller',
  request: { authenticatedFetch: jest.fn() },
  write: jest.fn(),
}));

const writeTicket = jest.mocked(write);
const fetchAttachment = jest.mocked(request.authenticatedFetch);

const PNG_HEADER = Uint8Array.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0, 0, 0, 0]);

describe('imageViewResult helpers', () => {
  it('recognizes native image_view tool names', () => {
    expect(isImageViewTool('image_view')).toBe(true);
    expect(isImageViewTool('view_image')).toBe(true);
    expect(isImageViewTool('image_view_mcp_files')).toBe(false);
    expect(isImageViewTool('file_read')).toBe(false);
  });

  it('reads path and machine from args, then from the stored result', () => {
    expect(imageViewTarget('{"path":"/tmp/ui_table_R.png","machine":"worker"}')).toEqual({
      path: '/tmp/ui_table_R.png',
      machine: 'worker',
    });
    expect(
      imageViewTarget('{}', '/tmp/ui_table_R.png (image/png, 22405 bytes)\n{"ok":true,"path":"/tmp/ui_table_R.png"}'),
    ).toEqual({
      path: '/tmp/ui_table_R.png',
      machine: 'local',
    });
  });

  it('treats error results as unsuccessful', () => {
    expect(imageViewSucceeded('Unable to view image: FileNotFoundError: missing')).toBe(false);
    expect(imageViewSucceeded('{"ok":false,"path":"/tmp/missing.png"}')).toBe(false);
    expect(
      imageViewSucceeded('/tmp/ui_table_R.png (image/png, 22405 bytes)\n{"ok":true,"path":"/tmp/ui_table_R.png"}'),
    ).toBe(true);
  });
});

describe('fetchImageViewBlob', () => {
  beforeEach(() => {
    writeTicket.mockReset();
    fetchAttachment.mockReset();
  });

  it('downloads the current file through a controller ticket', async () => {
    writeTicket.mockResolvedValueOnce({ url: '/api/ui/files/download/ticket-1' });
    fetchAttachment.mockResolvedValueOnce({
      ok: true,
      arrayBuffer: async () =>
        PNG_HEADER.buffer.slice(PNG_HEADER.byteOffset, PNG_HEADER.byteOffset + PNG_HEADER.byteLength),
    } as Response);

    const blob = await fetchImageViewBlob('/tmp/ui_table_R.png', 'local');
    expect(writeTicket).toHaveBeenCalledWith('files/download-ticket', {
      machine: 'local',
      path: '/tmp/ui_table_R.png',
    });
    expect(fetchAttachment).toHaveBeenCalledWith(
      '/api/lsm/controller/files/download/ticket-1',
      expect.objectContaining({ redirect: 'error' }),
    );
    expect(blob.type).toBe('image/png');
    expect(blob.size).toBe(PNG_HEADER.byteLength);
  });

  it('rejects a missing file so the text result can be shown', async () => {
    writeTicket.mockRejectedValueOnce(new Error('not found'));
    await expect(fetchImageViewBlob('/tmp/missing.png', 'local')).rejects.toThrow('not found');
  });
});
