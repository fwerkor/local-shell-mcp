import { memo, useMemo } from 'react';
import { useRecoilValue } from 'recoil';
import { ChevronDown } from 'lucide-react';
import { Button } from '@librechat/client';
import type { TMessageProps, TMessageIcon } from '~/common';
import type { ThreadRow } from '~/utils/thread';
import { getHeaderHoverLabel } from '~/components/Chat/Messages/ui/HeaderLabel';
import MarkdownLite from '~/components/Chat/Messages/Content/MarkdownLite';
import useMemoizedChatContext from '~/hooks/Messages/useMemoizedChatContext';
import useMessageActions from '~/hooks/Messages/useMessageActions';
import Container from '~/components/Chat/Messages/Content/Container';
import MessageIcon from '~/components/Chat/Messages/MessageIcon';
import MessageRow from '~/components/Chat/Messages/ui/MessageRow';
import { getHeaderPrefixForScreenReader, getMessageAriaLabel, cn } from '~/utils';
import { MessageContext } from '~/Providers';
import useLocalize from '~/hooks/useLocalize';
import store from '~/store';

/** The server's `compact_message_history` truncates a deferred turn's text to
 *  this many characters, so a shorter preview is the complete text and must not
 *  be faded as though it were cut off. */
const PREVIEW_TEXT_LIMIT = 512;

/** Bottom fade that shows the preview stopping short of the full turn, so the
 *  toggle below it reads as "there is more" rather than the row simply ending.
 *
 *  A `mask-image` stencil rather than a painted gradient, for the same reason
 *  `Reasoning`'s peek uses one: only alpha is read, so it is correct on any
 *  background. This preview renders on `presentation` for an assistant turn and
 *  inside a `surface-tertiary` bubble for a user turn, and a painted gradient
 *  would have to pick one of those and be wrong on the other.
 *
 *  The fade starts at `max(50%, 100% - 5rem)`: a fixed 5rem band on a tall
 *  preview, capped at half so a short one never fades away entirely. Tailwind
 *  has no mask utility that expresses this, hence the inline style. */
const PREVIEW_FADE = 'linear-gradient(to bottom, #000 max(50%, calc(100% - 5rem)), transparent)';

/**
 * The preview a deferred (oversized) historical turn renders before its body is
 * fetched. It is the message, not a placeholder: it goes through the same
 * `MessageRow`, `Container` and `markdown prose message-content` pipeline a
 * mounted row uses, so the stored text preview reads as ordinary prose instead
 * of raw Markdown source in an unstyled block.
 *
 * Only the text is rendered — no content parts — which is what keeps the
 * deferral worth having: the expensive tool/thinking tree stays unmounted until
 * "Show more" hydrates the body.
 */
const DeferredPreview = memo(function DeferredPreview({
  row,
  text,
  expand,
  currentEditId,
  setCurrentEditId,
}: {
  row: ThreadRow;
  /** The stored preview text; empty when this row is only waiting on its parent. */
  text: string;
  /** Hydrates the deferred body; the preview is replaced by the mounted row. */
  expand: () => void;
  currentEditId: TMessageProps['currentEditId'];
  setCurrentEditId: TMessageProps['setCurrentEditId'];
}) {
  const localize = useLocalize();
  const { message } = row;
  const enableUserMsgMarkdown = useRecoilValue(store.enableUserMsgMarkdown);
  const maximizeChatSpace = useRecoilValue(store.maximizeChatSpace);
  const isCreatedByUser = message.isCreatedByUser === true;

  /** The same label, author and conversation the mounted row derives, so the
   *  header does not change when the body arrives. */
  const { chatContext } = useMemoizedChatContext(message, false);
  const { agent, assistant, conversation, messageLabel, hasConfiguredSender } = useMessageActions({
    message,
    currentEditId,
    setCurrentEditId,
    chatContext,
  });

  const iconData: TMessageIcon = useMemo(
    () => ({
      endpoint: message.endpoint ?? conversation?.endpoint,
      model: message.model ?? conversation?.model,
      iconURL: message.iconURL,
      modelLabel: messageLabel,
      isCreatedByUser: message.isCreatedByUser,
    }),
    [
      message.endpoint,
      message.model,
      message.iconURL,
      message.isCreatedByUser,
      conversation?.endpoint,
      conversation?.model,
      messageLabel,
    ],
  );

  /** A preview never streams and is never the tail, so the context it hands the
   *  body carries the settled values a finished row renders with. */
  const messageContextValue = useMemo(
    () => ({
      messageId: message.messageId,
      isLatestMessage: false,
      isExpanded: false as const,
      isSubmitting: false,
      conversationId: conversation?.conversationId,
    }),
    [message.messageId, conversation?.conversationId],
  );

  /** Mirrors `DisplayMessage`: Markdown unless a user turn has the Markdown
   *  setting off, in which case the text is shown verbatim. */
  const renderMarkdown = !isCreatedByUser || enableUserMsgMarkdown;

  /** Only a truncated preview is faded. A complete one would read as a
   *  rendering fault, and a row still waiting on its parent has no text. */
  const truncated = text.length >= PREVIEW_TEXT_LIMIT;

  return (
    <MessageRow
      id={message.messageId}
      icon={<MessageIcon iconData={iconData} assistant={assistant} agent={agent} />}
      label={messageLabel ?? ''}
      hoverLabel={getHeaderHoverLabel(
        hasConfiguredSender,
        agent?.model,
        assistant?.model,
        message.model,
        conversation?.model,
      )}
      timestamp={message.createdAt ?? message.clientTimestamp}
      ariaLabel={getMessageAriaLabel(message, localize)}
      headerPrefix={getHeaderPrefixForScreenReader(message, localize)}
      isCreatedByUser={isCreatedByUser}
      fullWidth={maximizeChatSpace}
      footer={null}
    >
      <MessageContext.Provider value={messageContextValue}>
        <Container message={message}>
          <div
            className={cn(
              'markdown prose message-content dark:prose-invert light w-full break-words',
              isCreatedByUser && !enableUserMsgMarkdown && 'whitespace-pre-wrap',
              'text-text-primary',
            )}
            style={
              truncated ? { maskImage: PREVIEW_FADE, WebkitMaskImage: PREVIEW_FADE } : undefined
            }
            data-testid="deferred-preview-text"
          >
            {renderMarkdown ? (
              /* Code execution stays off: `MarkdownLite`'s runnable fences
               * resolve their tool-call key from a part index this preview has
               * no part for, so a Run Code button here would target nothing.
               * The body renders them for real once "Show more" mounts it. */
              <MarkdownLite content={text} codeExecution={false} />
            ) : (
              text
            )}
          </div>
          {/* A bordered pill rather than a bare link: the preview reads as a
           *  complete message, so the control that reveals the rest has to
           *  announce itself as one instead of looking like body text. */}
          <Button
            type="button"
            variant="subtle"
            onClick={expand}
            data-testid="deferred-preview-expand"
            className="mt-2 h-auto gap-1.5 rounded-full px-3 py-1 text-xs font-medium"
          >
            <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" />
            {localize('com_ui_show_more')}
          </Button>
        </Container>
      </MessageContext.Provider>
    </MessageRow>
  );
});

export default DeferredPreview;
