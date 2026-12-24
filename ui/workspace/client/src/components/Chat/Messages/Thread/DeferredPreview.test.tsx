/** @jest-environment-options {"url":"https://lsm.invalid/"} */
import { fireEvent, render, screen } from '@testing-library/react';
import type { TMessage } from 'librechat-data-provider';
import type { ThreadRow } from '~/utils/thread';
import DeferredPreview from './DeferredPreview';

/** The row chrome and prose pipeline are mocked down to markers that record
 *  which pipeline rendered the preview, so the test asserts the wiring rather
 *  than re-implementing Tailwind. */
jest.mock('~/components/Chat/Messages/ui/MessageRow', () => ({
  __esModule: true,
  default: ({
    id,
    label,
    isCreatedByUser,
    children,
  }: {
    id?: string;
    label: string;
    isCreatedByUser: boolean;
    children: React.ReactNode;
  }) => (
    <div
      data-testid="message-row"
      data-id={id}
      data-label={label}
      data-user={String(isCreatedByUser)}
      className="message-render"
    >
      {children}
    </div>
  ),
}));

jest.mock('~/components/Chat/Messages/Content/Container', () => ({
  __esModule: true,
  default: ({ children }: { children: React.ReactNode }) => (
    <div data-testid="container" className="text-message">
      {children}
    </div>
  ),
}));

jest.mock('~/components/Chat/Messages/Content/MarkdownLite', () => ({
  __esModule: true,
  default: ({ content, codeExecution }: { content: string; codeExecution?: boolean }) => (
    <div data-testid="markdown-lite" data-code-execution={String(codeExecution)}>
      {content}
    </div>
  ),
}));

jest.mock('~/components/Chat/Messages/MessageIcon', () => ({
  __esModule: true,
  default: () => <span data-testid="message-icon" />,
}));

jest.mock('~/components/Chat/Messages/ui/HeaderLabel', () => ({
  __esModule: true,
  getHeaderHoverLabel: () => undefined,
}));

jest.mock('@librechat/client', () => ({
  Button: ({ children, ...props }: React.ComponentProps<'button'> & { variant?: string }) => (
    <button {...props} data-variant={props.variant}>
      {children}
    </button>
  ),
}));

jest.mock('lucide-react', () => ({ ChevronDown: () => <span data-testid="chevron" /> }));

jest.mock('recoil', () => ({
  useRecoilValue: (atom: { key?: string }) => {
    if (atom?.key === 'maximizeChatSpace') return false;
    if (atom?.key === 'enableUserMsgMarkdown') return mockUserMsgMarkdown;
    return true;
  },
}));

jest.mock('~/hooks/useLocalize', () => ({
  __esModule: true,
  default: () => (key: string) => key,
}));

jest.mock('~/hooks/Messages/useMemoizedChatContext', () => ({
  __esModule: true,
  default: () => ({ chatContext: { conversation: { conversationId: 'convo' } } }),
}));

jest.mock('~/hooks/Messages/useMessageActions', () => ({
  __esModule: true,
  default: ({ message }: { message: TMessage }) => ({
    agent: undefined,
    assistant: undefined,
    conversation: { conversationId: 'convo', endpoint: 'openAI', model: 'gpt' },
    messageLabel: message.sender ?? '',
    hasConfiguredSender: false,
  }),
}));

jest.mock('~/utils', () => ({
  cn: (...values: unknown[]) => values.filter(Boolean).join(' '),
  getMessageAriaLabel: () => 'message',
  getHeaderPrefixForScreenReader: () => 'response: ',
}));

jest.mock('~/Providers', () => ({
  MessageContext: {
    Provider: ({ children }: { children: React.ReactNode }) => (
      <div data-testid="message-context">{children}</div>
    ),
  },
}));

jest.mock('~/store', () => ({
  __esModule: true,
  default: {
    enableUserMsgMarkdown: { key: 'enableUserMsgMarkdown' },
    maximizeChatSpace: { key: 'maximizeChatSpace' },
  },
}));

/** `jest.mock` factories may only read variables prefixed with `mock`. */
let mockUserMsgMarkdown = true;

const row = (message: Partial<TMessage>): ThreadRow =>
  ({
    message: {
      messageId: 'message-1',
      isCreatedByUser: false,
      sender: '廉价大模型',
      text: '',
      createdAt: '2026-12-24T02:00:00.000Z',
      ...message,
    } as TMessage,
  }) as ThreadRow;

const renderPreview = (message: Partial<TMessage>, text: string, expand = jest.fn()) => {
  const result = render(
    <DeferredPreview
      row={row(message)}
      text={text}
      expand={expand}
      currentEditId={null}
      setCurrentEditId={jest.fn()}
    />,
  );
  return { ...result, expand };
};

describe('DeferredPreview', () => {
  beforeEach(() => {
    mockUserMsgMarkdown = true;
  });

  it('renders the stored preview through the message row and prose pipeline', () => {
    renderPreview({ historyStub: true }, '# 第二讲：伪随机性\n\n这一讲是**技术核心**。');

    /* Same outer row chrome as a mounted message, addressed by message id. */
    const row = screen.getByTestId('message-row');
    expect(row).toHaveAttribute('data-id', 'message-1');
    expect(row).toHaveClass('message-render');
    expect(row).toHaveAttribute('data-label', '廉价大模型');

    /* The text goes through the markdown pipeline, not raw source in a
     * `whitespace-pre-wrap` block, and code execution stays off because the
     * preview has no message context to run against. */
    const markdown = screen.getByTestId('markdown-lite');
    expect(markdown).toHaveAttribute('data-code-execution', 'false');
    expect(markdown).toHaveTextContent('# 第二讲：伪随机性');
    expect(markdown.parentElement).toHaveClass('markdown', 'prose', 'message-content');
    expect(markdown.parentElement).not.toHaveClass('whitespace-pre-wrap');

    /* Header and prose sit inside the same container a mounted row uses. */
    expect(screen.getByTestId('message-row')).toContainElement(screen.getByTestId('container'));
    expect(screen.getByTestId('container')).toContainElement(markdown);
  });

  it('shows the raw text verbatim for a user turn with user Markdown off', () => {
    mockUserMsgMarkdown = false;
    renderPreview({ isCreatedByUser: true, sender: 'User' }, '**not** markdown');

    expect(screen.queryByTestId('markdown-lite')).toBeNull();
    const body = screen.getByText('**not** markdown');
    expect(body).toHaveClass('markdown', 'prose', 'message-content', 'whitespace-pre-wrap');
    expect(screen.getByTestId('message-row')).toHaveAttribute('data-user', 'true');
  });

  it('offers Show more and hydrates the deferred body on click', () => {
    const { expand } = renderPreview({ historyStub: true }, 'preview');
    const toggle = screen.getByRole('button', { name: 'com_ui_show_more' });
    expect(expand).not.toHaveBeenCalled();
    fireEvent.click(toggle);
    expect(expand).toHaveBeenCalledTimes(1);
  });

  it('renders the chrome without text while a row only waits on its parent', () => {
    const { expand } = renderPreview({}, '');

    expect(screen.getByTestId('message-row')).toHaveAttribute('data-id', 'message-1');
    expect(screen.getByTestId('markdown-lite')).toBeEmptyDOMElement();
    fireEvent.click(screen.getByRole('button', { name: 'com_ui_show_more' }));
    expect(expand).toHaveBeenCalledTimes(1);
  });
});
