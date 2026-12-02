import { useCallback, useEffect, useState } from 'react';
import { v4 } from 'uuid';
import { useRecoilCallback } from 'recoil';
import type { TMessage } from 'librechat-data-provider';
import store from '~/store';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useToastContext } from '@librechat/client';
import {
  Constants,
  QueryKeys,
  dataService,
  isCompactedLeaf,
  isAssistantsEndpoint,
} from 'librechat-data-provider';
import useLocalize from '~/hooks/useLocalize';
import { useLatestMessage } from '~/hooks/Messages/useLatestMessage';
import { useChatContext } from '~/Providers';

/**
 * An Assistants thread lives on the provider, so a summary inserted into the
 * local history would compact nothing. Callers hide the action there.
 */
export const supportsCompaction = (endpoint?: string | null): boolean =>
  !isAssistantsEndpoint(endpoint);

/**
 * Manual context compaction is admitted by the server independently of
 * ordinary message submission and workspace/revalidation guards.
 */
export default function useCompactConversation() {
  const { index, conversation, isSubmitting } = useChatContext();
  const latestMessage = useLatestMessage(index);
  const localize = useLocalize();
  const { showToast } = useToastContext();
  const [requestingConversation, setRequestingConversation] = useState<string | null>(null);
  const queryClient = useQueryClient();
  const conversationId = conversation?.conversationId;
  const hasConversation =
    conversationId != null &&
    conversationId !== Constants.NEW_CONVO &&
    conversationId !== Constants.PENDING_CONVO;
  const requesting = requestingConversation != null && requestingConversation === conversationId;
  const statusKey = ['lsm-active-compaction', conversationId];
  const activeStatus = useQuery(statusKey, () => dataService.getActiveCompaction(conversationId!), {
    enabled: hasConversation,
    staleTime: 0,
    refetchOnMount: 'always',
    refetchInterval: (data) => (isSubmitting || data?.active || requesting ? 2000 : false),
  });
  const [live, setLive] = useState<{
    conversationId: string;
    receipt: Awaited<ReturnType<typeof dataService.requestLiveCompaction>>;
  } | null>(null);
  const receipt = activeStatus.data?.receipt;
  useEffect(() => {
    if (receipt && conversationId) {
      setLive({ conversationId, receipt });
    }
  }, [conversationId, receipt]);
  const livePending = live != null && live.conversationId === conversationId;
  const liveStatus = useQuery(
    ['lsm-live-compaction', live?.receipt.runId, live?.receipt.requestId],
    () => dataService.getLiveCompactionStatus(live!.receipt),
    { enabled: livePending, refetchInterval: 2000, retry: 2, staleTime: 0 },
  );
  // The terminal result is authoritative even if the SSE final frame was
  // dropped or a conversation was remounted. Fence cleanup to this exact
  // generation so a late poll cannot stop a newer chat turn.
  const settleManual = useRecoilCallback(
    ({ snapshot, set }) =>
      (cid: string, result: NonNullable<typeof liveStatus.data>) => {
        const submission = snapshot.getLoadable(store.submissionByIndex(index)).getValue();
        const epoch = snapshot
          .getLoadable(store.activeGenerationCreatedAtByConvoId(cid))
          .getValue();
        const matches =
          submission?.conversation?.conversationId === cid &&
          submission.initialResponse?.messageId === result.responseMessageId;
        const idleOrMatching = submission == null || matches;
        if (idleOrMatching && (matches || epoch === result.generationCreatedAt)) {
          set(store.submissionByIndex(index), null);
          set(store.isSubmittingFamily(index), false);
          set(store.showStopButtonByIndex(index), false);
          set(store.submissionStartFamily(index), null);
          set(store.activeGenerationCreatedAtByConvoId(cid), null);
        }
        queryClient.setQueryData<{ active: boolean; createdAt?: number }>(
          ['streamStatus', cid],
          (current) =>
            current?.createdAt === result.generationCreatedAt
              ? { ...current, active: false }
              : current,
        );
        if (result.responseMessage != null) {
          const message = result.responseMessage;
          queryClient.setQueryData<TMessage[]>([QueryKeys.messages, cid], (current) => {
            if (current == null) {
              return current;
            }
            const existing = current.findIndex((m) => m.messageId === message.messageId);
            if (existing === -1) {
              return [...current, message];
            }
            const next = [...current];
            next[existing] = message;
            return next;
          });
        }
        void queryClient.invalidateQueries(['streamStatus', cid]);
        void queryClient.invalidateQueries([QueryKeys.messages, cid]);
        void queryClient.invalidateQueries([QueryKeys.activeJobs]);
      },
    [index, queryClient],
  );
  useEffect(() => {
    if (!livePending || liveStatus.data == null || liveStatus.data.status === 'pending') {
      return;
    }
    const success = liveStatus.data.status === 'complete';
    showToast({
      message: success
        ? localize('com_ui_context_compacted_by_you')
        : localize('com_ui_failed_subject', { 0: localize('com_ui_context_compact') }),
      status: success ? 'success' : 'error',
    });
    setLive(null);
    queryClient.setQueryData<{ active: boolean; receipt?: typeof receipt }>(
      ['lsm-active-compaction', conversationId],
      (current) =>
        current?.receipt?.runId === live?.receipt.runId &&
        current?.receipt?.requestId === live?.receipt.requestId
          ? { active: false }
          : current,
    );
    void queryClient.invalidateQueries(['lsm-active-compaction', conversationId]);
    if (live?.receipt.requestId === 'manual') {
      if (conversationId != null) {
        settleManual(conversationId, liveStatus.data);
      }
    }
  }, [
    livePending,
    liveStatus.data,
    live?.receipt.requestId,
    settleManual,
    localize,
    showToast,
    queryClient,
    conversationId,
  ]);
  const isCompacting = requesting || livePending || activeStatus.data?.active === true;
  const canCompact =
    hasConversation &&
    !isCompacting &&
    !activeStatus.isLoading &&
    (isSubmitting ||
      (latestMessage != null &&
        latestMessage.parentMessageId != null &&
        !isCompactedLeaf(latestMessage)));

  const compact = useCallback(() => {
    if (!canCompact || conversationId == null) {
      return;
    }
    setRequestingConversation(conversationId);
    void dataService
      .requestLiveCompaction(conversationId, latestMessage?.messageId ?? null, v4())
      .then(
        (receipt) => {
          setLive({ conversationId, receipt });
          queryClient.setQueryData(['lsm-active-compaction', conversationId], {
            active: true,
            receipt,
          });
          void queryClient.invalidateQueries([QueryKeys.activeJobs]);
        },
        async (error: unknown) => {
          const recovered = await dataService.getActiveCompaction(conversationId).catch(() => null);
          if (recovered?.active && recovered.receipt) {
            setLive({ conversationId, receipt: recovered.receipt });
            queryClient.setQueryData(['lsm-active-compaction', conversationId], recovered);
            return;
          }
          const response = (
            error as {
              response?: { status?: number; data?: { detail?: unknown } | string };
            }
          )?.response;
          const detail =
            typeof response?.data === 'string'
              ? response.data
              : typeof response?.data?.detail === 'string'
                ? response.data.detail
                : '';
          const reason = response?.status
            ? ` (HTTP ${response.status})${detail ? ': ' + detail.slice(0, 300) : ''}`
            : '';
          showToast({
            message:
              localize('com_ui_failed_subject', { 0: localize('com_ui_context_compact') }) + reason,
            status: 'error',
          });
          void queryClient.invalidateQueries(['lsm-active-compaction', conversationId]);
          void queryClient.invalidateQueries(['streamStatus', conversationId]);
          void queryClient.invalidateQueries([QueryKeys.messages, conversationId]);
          void queryClient.invalidateQueries([QueryKeys.activeJobs]);
        },
      )
      .finally(() =>
        setRequestingConversation((current) => (current === conversationId ? null : current)),
      );
  }, [canCompact, conversationId, latestMessage, localize, queryClient, showToast]);

  return { compact, canCompact, isCompacting };
}
