/** @jest-environment-options {"url":"https://lsm.invalid/"} */
import { render, screen, within } from '@testing-library/react';
import { RecoilRoot } from 'recoil';
import type { TMessage } from 'librechat-data-provider';
import type { ThreadRow } from '~/utils/thread';
import DeferredPreview from './DeferredPreview';

/**
 * Integration coverage: `MessageRow`, `Container` and `MarkdownLite` are the
 * REAL modules here, so this asserts the deferred preview produces the same
 * prose markup a mounted message does — a real heading and real emphasis —
 * rather than the raw Markdown source the previous unstyled block showed.
 */

jest.mock('~/components/Chat/Messages/MessageIcon', () => ({
  __esModule: true,
  default: () => <span data-testid="message-icon" />,
}));

/** Network-backed lookups the row chrome reaches for; none affect layout. */
jest.mock('~/data-provider', () => ({
  useGetEndpointsQuery: () => ({ data: {} }),
  useFileDownload: () => ({ refetch: jest.fn() }),
}));

jest.mock('~/hooks/Roles/useHasAccess', () => ({
  __esModule: true,
  default: () => true,
}));

jest.mock('~/hooks/Messages/useMemoizedChatContext', () => ({
  __esModule: true,
  default: () => ({
    chatContext: { conversation: { conversationId: 'convo', endpoint: 'openAI', model: 'gpt' } },
  }),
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

/** The stored 512-character preview of a real oversized turn, verbatim. */
const PREVIEW = [
  '我先看一下你 Windows 桌面上的课程资料是否还在，用它来对齐后面的讲解。',
  '',
  '---',
  '',
  '# 第二讲：伪随机性（速查册 06–07）',
  '',
  '这一讲是整门课的**技术核心**。前面讲"安全是什么意思"，现在开始讲"怎么造出安全的东西"。',
  '',
  '## 1. 先补一个前置：可忽略函数 negl',
].join('\n');

const row = (message: Partial<TMessage>): ThreadRow =>
  ({
    message: {
      messageId: 'message-1',
      isCreatedByUser: false,
      sender: '廉价大模型',
      text: PREVIEW,
      createdAt: '2026-12-24T02:00:00.000Z',
      historyStub: true,
      ...message,
    } as TMessage,
  }) as ThreadRow;

const renderPreview = (text: string) =>
  render(
    <RecoilRoot>
      <DeferredPreview
        row={row({})}
        text={text}
        expand={jest.fn()}
        currentEditId={null}
        setCurrentEditId={jest.fn()}
      />
    </RecoilRoot>,
  );

describe('DeferredPreview (real row chrome)', () => {
  it('renders stored Markdown as prose, not as raw source', () => {
    const { container } = renderPreview(PREVIEW);

    /* The prose container is the same one a mounted message renders into. */
    const body = container.querySelector('.markdown.prose.message-content');
    expect(body).not.toBeNull();
    expect(body).not.toHaveClass('whitespace-pre-wrap');

    /* Real markdown elements, which the previous unstyled block could never
     * produce because it printed the source verbatim. Scoped to the prose body:
     * the row chrome also renders the author name as an `<h2>`. */
    expect(within(body as HTMLElement).getByRole('heading', { level: 1 })).toHaveTextContent(
      '第二讲：伪随机性',
    );
    expect(within(body as HTMLElement).getByRole('heading', { level: 2 })).toHaveTextContent(
      '可忽略函数 negl',
    );
    expect((body as HTMLElement).querySelector('strong')).toHaveTextContent('技术核心');
    expect((body as HTMLElement).querySelector('hr')).not.toBeNull();

    /* No Markdown syntax leaks into the rendered text. */
    expect((body as HTMLElement).textContent).not.toContain('**');
    expect((body as HTMLElement).textContent).not.toContain('## ');
    expect((body as HTMLElement).textContent).not.toContain('# 第二讲');

    /* It is a real message row, with the author's name and the toggle. The
     * toggle uses the real i18n catalog, so it reads "Show more" in English. */
    expect(container.querySelector('.message-render')).not.toBeNull();
    expect(screen.getByText('廉价大模型')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Show more' })).toBeInTheDocument();
  });

  it('keeps the row anchored by message id so bookmark jumps still land', () => {
    const { container } = renderPreview(PREVIEW);
    expect(container.querySelector('#message-1')).not.toBeNull();
  });

  describe('bottom fade', () => {
    /** The body element carries the fade, so read its inline mask. */
    const bodyOf = (container: HTMLElement) =>
      container.querySelector('[data-testid="deferred-preview-text"]') as HTMLElement;

    it('fades a preview the server truncated at its character limit', () => {
      const truncated = 'x'.repeat(512);
      const { container } = renderPreview(truncated);
      const style = bodyOf(container).style;
      expect(style.maskImage || style.webkitMaskImage).toContain('linear-gradient');
    });

    it('leaves a preview that fits under the limit unfaded, since nothing is cut off', () => {
      const { container } = renderPreview('# Short turn\n\nComplete text.');
      const style = bodyOf(container).style;
      /* jsdom reports an unset mask as undefined rather than ''. */
      expect(style.maskImage || style.webkitMaskImage).toBeFalsy();
    });

    it('leaves a row that only waits on its parent unfaded, since it has no text', () => {
      const { container } = renderPreview('');
      const style = bodyOf(container).style;
      expect(style.maskImage || style.webkitMaskImage).toBeFalsy();
    });

    it('fades to transparent at the bottom so the row dissolves into its own surface', () => {
      const { container } = renderPreview('x'.repeat(512));
      const fade = bodyOf(container).style.maskImage || bodyOf(container).style.webkitMaskImage;
      /* Alpha only: correct on the assistant surface and inside a user bubble
       * alike, unlike a painted gradient in either surface color. */
      expect(fade).toContain('to bottom');
      expect(fade).toContain('transparent');
    });
  });

  it('offers the toggle as a bordered pill, not a bare link', () => {
    renderPreview(PREVIEW);
    const toggle = screen.getByRole('button', { name: 'Show more' });
    expect(toggle).toHaveClass('rounded-full', 'border', 'font-medium');
  });
});
