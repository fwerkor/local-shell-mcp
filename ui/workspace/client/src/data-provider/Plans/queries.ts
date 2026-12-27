import { useEffect, useRef } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Constants, QueryKeys, dataService } from 'librechat-data-provider';
import type { ChatPlanView } from 'librechat-data-provider';
import type { UseQueryOptions } from '@tanstack/react-query';

const ACTIVE_REFRESH_MS = 2_000;
const SUBMITTING_REFRESH_MS = 5_000;
const DISCOVERY_WINDOW_MS = 10_000;
const QUIET_REFRESH_MS = 60_000;

export const chatPlanRefetchInterval = (
  view: ChatPlanView | undefined,
  isSubmitting: boolean,
  discoveryDeadline: number,
  now = Date.now(),
): number => {
  if (view?.plan?.status === 'active') return ACTIVE_REFRESH_MS;
  if (now < discoveryDeadline || isSubmitting) return SUBMITTING_REFRESH_MS;
  return QUIET_REFRESH_MS;
};

/** The latest explicitly bound plan remains visible after it pauses or completes. */
export const useChatPlanQuery = (
  conversationId: string,
  isSubmitting = false,
  config?: UseQueryOptions<ChatPlanView>,
) => {
  const previous = useRef({ conversationId, isSubmitting });
  const discoveryDeadline = useRef(0);
  const query = useQuery<ChatPlanView>(
    [QueryKeys.chatPlan, conversationId],
    () => dataService.getChatPlan(conversationId),
    {
      enabled:
        conversationId !== '' &&
        conversationId !== Constants.NEW_CONVO &&
        conversationId !== Constants.PENDING_CONVO,
      staleTime: 1_000,
      refetchOnWindowFocus: true,
      refetchInterval: (view) =>
        chatPlanRefetchInterval(view, isSubmitting, discoveryDeadline.current),
      refetchIntervalInBackground: false,
      ...config,
    },
  );

  const { refetch } = query;
  useEffect(() => {
    const last = previous.current;
    previous.current = { conversationId, isSubmitting };
    if (last.conversationId !== conversationId) {
      discoveryDeadline.current = 0;
      return;
    }
    if (last.isSubmitting && !isSubmitting && config?.enabled !== false) {
      discoveryDeadline.current = Date.now() + DISCOVERY_WINDOW_MS;
      void refetch();
    }
  }, [conversationId, isSubmitting, refetch, config?.enabled]);

  return query;
};
