import React from 'react';
import { act, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { request } from 'librechat-data-provider';
import {
  useConversationReadReceipt,
  unreadMarker,
  notifyConversationCompletion,
  isAttentionMarker,
} from './unread';

jest.mock('librechat-data-provider', () => ({
  apiBaseUrl: () => '',
  request: { get: jest.fn(), post: jest.fn() },
}));

const get = jest.mocked(request.get);
const post = jest.mocked(request.post);

it('acknowledges the opened chat and new completions but not a manual unread mark', async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  let unread: Record<string, string> = { a: 'run:old', b: 'run:background' };
  get.mockImplementation(async () => ({ unread: { ...unread } }) as never);
  post.mockImplementation(async (_url, body) => {
    if (unread[body.conversationId] === body.expected) {
      delete unread[body.conversationId];
    }
    return {};
  });
  const wrapper = ({ children }: { children: React.ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  const { rerender, unmount } = renderHook(({ id }) => useConversationReadReceipt(id, true), {
    wrapper,
    initialProps: { id: 'a' },
  });
  await waitFor(() => expect(unread.a).toBeUndefined());
  expect(unread.b).toBe('run:background');

  async function publish(id: string, marker: string) {
    unread[id] = marker;
    await act(async () => {
      await client.invalidateQueries(['lsm-conversation-unread']);
    });
  }

  unread.a = 'run:sse';
  await act(async () => {
    notifyConversationCompletion('a', 'run:sse');
  });
  await waitFor(() => expect(unread.a).toBeUndefined());
  await publish('a', 'run:new');
  await waitFor(() => expect(unread.a).toBeUndefined());
  await publish('a', 'manual:explicit');
  expect(unread.a).toBe('manual:explicit');
  rerender({ id: 'b' });
  await waitFor(() => expect(unread.b).toBeUndefined());
  expect(unread.a).toBe('manual:explicit');
  rerender({ id: 'a' });
  await waitFor(() => expect(unread.a).toBeUndefined());
  unmount();
  client.clear();
});

it('does not interpret inherited object properties as unread markers', () => {
  expect(unreadMarker({ unread: {} }, 'constructor')).toBeUndefined();
});

it('keeps a failed run and a parked question until they are resolved', async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const unread: Record<string, string> = { a: 'fail:run_1' };
  get.mockImplementation(async () => ({ unread: { ...unread } }) as never);
  post.mockImplementation(async (_url, body) => {
    if (unread[body.conversationId] === body.expected) {
      delete unread[body.conversationId];
    }
    return {};
  });
  const wrapper = ({ children }: { children: React.ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  const { rerender, unmount } = renderHook(({ id }) => useConversationReadReceipt(id, true), {
    wrapper,
    initialProps: { id: 'a' },
  });

  /** Leave and re-enter a chat; two synchronous rerenders would batch into one. */
  async function leaveAndReturn(id: string) {
    rerender({ id: 'other' });
    await act(async () => {
      await client.invalidateQueries(['lsm-conversation-unread']);
    });
    rerender({ id });
    await act(async () => {});
  }

  // Opening the failed chat, re-entering it, and a completion event for it
  // must all leave the attention state in place.
  await act(async () => {});
  expect(unread.a).toBe('fail:run_1');
  await leaveAndReturn('a');
  await act(async () => {
    notifyConversationCompletion('a', 'fail:run_1');
    notifyConversationCompletion('a', 'ask:run_1:action_1');
  });
  expect(unread.a).toBe('fail:run_1');

  // A parked question is likewise never auto-acknowledged.
  unread.a = 'ask:run_2:action_2';
  await leaveAndReturn('a');
  expect(unread.a).toBe('ask:run_2:action_2');

  // Only a completed answer is acknowledged by having the chat open.
  unread.a = 'run:run_3';
  await leaveAndReturn('a');
  await waitFor(() => expect(unread.a).toBeUndefined());

  unmount();
  client.clear();
});

it('classifies attention markers apart from completed answers', () => {
  expect(isAttentionMarker('fail:run_1')).toBe(true);
  expect(isAttentionMarker('ask:run_1:action_1')).toBe(true);
  expect(isAttentionMarker('run:run_1')).toBe(false);
  expect(isAttentionMarker('manual:1')).toBe(false);
  expect(isAttentionMarker(undefined)).toBe(false);
});
