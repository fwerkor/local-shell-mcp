import { useCallback, useEffect, useState } from 'react';
import { v4 } from 'uuid';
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
    void queryClient.invalidateQueries(['lsm-active-compaction', conversationId]);
    if (live?.receipt.requestId === 'manual') {
      void queryClient.invalidateQueries([QueryKeys.messages, conversationId]);
      void queryClient.invalidateQueries([QueryKeys.activeJobs]);
    }
  }, [
    livePending,
    liveStatus.data,
    live?.receipt.requestId,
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
        () =>
          showToast({
            message: localize('com_ui_failed_subject', { 0: localize('com_ui_context_compact') }),
            status: 'error',
          }),
      )
      .finally(() =>
        setRequestingConversation((current) => (current === conversationId ? null : current)),
      );
  }, [canCompact, conversationId, latestMessage, localize, queryClient, showToast]);

  return { compact, canCompact, isCompacting };
}
