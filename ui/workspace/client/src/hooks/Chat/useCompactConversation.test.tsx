import type { PropsWithChildren } from 'react';
import { act, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { RecoilRoot } from 'recoil';
import useCompactConversation from './useCompactConversation';

const mockAsk = jest.fn(() => true);
const mockActive = jest.fn();
const mockLiveStatus = jest.fn();
const mockRequest = jest.fn();
const mockToast = jest.fn();
let mockConversationId = 'first';
let mockSubmitting = false;

jest.mock('~/store', () => {
  const { atomFamily } = jest.requireActual('recoil');
  return {
    __esModule: true,
    default: {
      submissionByIndex: atomFamily({ key: 'compactTestSubmission', default: null }),
      isSubmittingFamily: atomFamily({ key: 'compactTestSubmitting', default: false }),
      showStopButtonByIndex: atomFamily({ key: 'compactTestStop', default: false }),
      submissionStartFamily: atomFamily({ key: 'compactTestStart', default: null }),
      activeGenerationCreatedAtByConvoId: atomFamily({ key: 'compactTestEpoch', default: null }),
    },
  };
});
jest.mock('~/Providers', () => ({
  useChatContext: () => ({
    ask: mockAsk,
    index: 0,
    conversation: { conversationId: mockConversationId },
    isSubmitting: mockSubmitting,
  }),
}));
jest.mock('~/hooks/Messages/useLatestMessage', () => ({
  useLatestMessage: () => ({ messageId: 'leaf', parentMessageId: 'parent' }),
}));
jest.mock('~/hooks/useLocalize', () => () => (key: string) => key);
jest.mock(
  '@librechat/client',
  () => ({
    useToastContext: () => ({ showToast: mockToast }),
  }),
  { virtual: true },
);
jest.mock(
  'librechat-data-provider',
  () => ({
    Constants: { NEW_CONVO: 'new', PENDING_CONVO: 'pending' },
    QueryKeys: { messages: 'messages', activeJobs: 'activeJobs' },
    isCompactedLeaf: () => false,
    isAssistantsEndpoint: () => false,
    dataService: {
      getActiveCompaction: (id: string) => mockActive(id),
      requestLiveCompaction: (...args: unknown[]) => mockRequest(...args),
      getLiveCompactionStatus: (receipt: unknown) => mockLiveStatus(receipt),
    },
  }),
  { virtual: true },
);

function wrapperFor(client: QueryClient) {
  return function Wrapper({ children }: PropsWithChildren) {
    return (
      <RecoilRoot>
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      </RecoilRoot>
    );
  };
}

beforeEach(() => {
  mockConversationId = 'first';
  mockSubmitting = false;
  mockActive.mockReset();
  mockLiveStatus.mockReset();
  mockRequest.mockReset();
  mockAsk.mockClear();
  mockToast.mockClear();
});

it('recovers an independent compaction after remount without a submitting flag', async () => {
  mockActive.mockImplementation(async (id) => ({ active: id === 'first' }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const first = renderHook(() => useCompactConversation(), { wrapper: wrapperFor(client) });
  await waitFor(() => expect(first.result.current.isCompacting).toBe(true));
  first.unmount();
  mockConversationId = 'second';
  const second = renderHook(() => useCompactConversation(), { wrapper: wrapperFor(client) });
  await waitFor(() => expect(second.result.current.canCompact).toBe(true));
  expect(second.result.current.isCompacting).toBe(false);
  second.unmount();
  mockConversationId = 'first';
  // A new client also verifies that reload does not depend on local cache.
  const resumedClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const resumed = renderHook(() => useCompactConversation(), {
    wrapper: wrapperFor(resumedClient),
  });
  await waitFor(() => expect(resumed.result.current.isCompacting).toBe(true));
  expect(resumed.result.current.canCompact).toBe(false);
  mockActive.mockResolvedValue({ active: false });
  await act(async () => {
    await resumedClient.invalidateQueries(['lsm-active-compaction', 'first']);
  });
  await waitFor(() => expect(resumed.result.current.isCompacting).toBe(false));
  resumed.unmount();
  client.clear();
  resumedClient.clear();
});

it('recovers the live-compaction receipt after remount and settles from the server', async () => {
  const receipt = { runId: 'run', requestId: 'request' };
  mockActive.mockResolvedValue({ active: true, receipt });
  mockLiveStatus.mockResolvedValue({ status: 'pending' });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const resumed = renderHook(() => useCompactConversation(), { wrapper: wrapperFor(client) });
  await waitFor(() => expect(mockLiveStatus).toHaveBeenCalledWith(receipt));
  expect(resumed.result.current.isCompacting).toBe(true);
  mockActive.mockResolvedValue({ active: false });
  mockLiveStatus.mockResolvedValue({ status: 'complete' });
  await act(async () => {
    await client.invalidateQueries(['lsm-live-compaction', 'run', 'request']);
  });
  await waitFor(() => expect(resumed.result.current.isCompacting).toBe(false));
  expect(mockToast).toHaveBeenCalledWith({
    message: 'com_ui_context_compacted_by_you',
    status: 'success',
  });
  resumed.unmount();
  client.clear();
});

it('starts compaction directly without the ordinary chat submission guard', async () => {
  const receipt = { runId: 'run', requestId: 'manual' };
  mockActive.mockResolvedValue({ active: false });
  mockRequest.mockResolvedValue(receipt);
  mockLiveStatus.mockResolvedValue({ status: 'pending' });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const hook = renderHook(() => useCompactConversation(), { wrapper: wrapperFor(client) });
  await waitFor(() => expect(hook.result.current.canCompact).toBe(true));
  act(() => hook.result.current.compact());
  await waitFor(() =>
    expect(mockRequest).toHaveBeenCalledWith('first', 'leaf', expect.any(String)),
  );
  expect(mockAsk).not.toHaveBeenCalled();
  await waitFor(() => expect(mockLiveStatus).toHaveBeenCalledWith(receipt));
  expect(hook.result.current.isCompacting).toBe(true);
  mockLiveStatus.mockResolvedValue({ status: 'complete' });
  await act(async () => {
    await client.invalidateQueries(['lsm-live-compaction', 'run', 'manual']);
  });
  await waitFor(() => expect(hook.result.current.isCompacting).toBe(false));
  expect(mockToast).toHaveBeenCalledWith({
    message: 'com_ui_context_compacted_by_you',
    status: 'success',
  });
  hook.unmount();
  client.clear();
});

it('reports a refused server request', async () => {
  mockActive.mockResolvedValue({ active: false });
  mockRequest.mockRejectedValue(new Error('refused'));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const hook = renderHook(() => useCompactConversation(), { wrapper: wrapperFor(client) });
  await waitFor(() => expect(hook.result.current.canCompact).toBe(true));
  act(() => hook.result.current.compact());
  await waitFor(() =>
    expect(mockToast).toHaveBeenCalledWith({
      message: 'com_ui_failed_subject',
      status: 'error',
    }),
  );
  expect(hook.result.current.isCompacting).toBe(false);
  hook.unmount();
  client.clear();
});
