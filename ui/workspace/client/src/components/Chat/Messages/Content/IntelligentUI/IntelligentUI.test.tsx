import React from 'react';
import ReactMarkdown from 'react-markdown';
import { fireEvent, render, screen } from '@testing-library/react';
import IntelligentUI from './index';
import { progressKey, readProgress, saveProgress } from './progress';
import { createMarkdownSplitter } from '../splitMarkdown';
import { remarkIntelligentUI, widgetAnnouncement } from './remark';
import { MAX_SOURCE, MAX_STATE, frameDocument } from './sandbox';

let mockEnabled = true;
let mockStreaming = false;
const mockSetValue = jest.fn();
jest.mock('recoil', () => ({ useRecoilValue: () => mockEnabled }));
jest.mock('~/store', () => ({ intelligentUI: 'intelligentUI' }));
jest.mock('~/store/serverPreferences', () => ({ serverPreferences: { accountId: 'me' } }));
jest.mock('~/hooks', () => ({ useLocalize: () => (key: string) => key }));
jest.mock('~/Providers', () => ({
  useMessageContext: () => ({
    isSubmitting: mockStreaming,
    isLatestMessage: true,
    messageId: 'a',
    conversationId: 'c',
  }),
}));
jest.mock('~/Providers/ChatFormContext', () => ({
  useOptionalChatFormContext: () => ({ getValues: () => 'draft', setValue: mockSetValue }),
}));

const props = {
  source: '<b>Example</b><script>lsm.save(42)</script>',
  title: 'Counter',
  phase: 'ready',
  slot: '0',
};
const markdown = [
  'Intro',
  '```lsmui Counter',
  props.source,
  '```',
  '```html',
  '<p>source</p>',
  '```',
].join('\n');

const originalChannel = globalThis.MessageChannel;
beforeAll(() => {
  // jsdom has no transferable ports. The Chromium test exercises the actual channel.
  Object.defineProperty(globalThis, 'MessageChannel', {
    configurable: true,
    value: class {
      port1 = { close: jest.fn(), postMessage: jest.fn() };
      port2 = {};
    },
  });
});
afterAll(() => {
  Object.defineProperty(globalThis, 'MessageChannel', {
    configurable: true,
    value: originalChannel,
  });
});

beforeEach(() => {
  mockEnabled = true;
  mockStreaming = false;
  mockSetValue.mockClear();
  localStorage.clear();
});

test('only the full assistant pipeline recognizes dedicated, top-level app fences', () => {
  const { rerender, container } = render(<ReactMarkdown>{markdown}</ReactMarkdown>);
  expect(container.querySelectorAll('pre')).toHaveLength(2);
  rerender(
    <ReactMarkdown
      remarkPlugins={[remarkIntelligentUI]}
      components={
        { 'lsm-widget': IntelligentUI } as React.ComponentProps<typeof ReactMarkdown>['components']
      }
    >
      {markdown}
    </ReactMarkdown>,
  );
  expect(container.querySelector('iframe[title="Counter"]')).toBeTruthy();
  expect(container.querySelectorAll('pre')).toHaveLength(1);
  expect(container.querySelector('script')).toBeNull();
  expect(widgetAnnouncement(markdown)).toBe('Intro\nCounter\n```html\n<p>source</p>\n```');
});

test('a shorter fence cannot activate an unfinished app', () => {
  const { container } = render(
    <ReactMarkdown
      remarkPlugins={[remarkIntelligentUI]}
      components={
        { 'lsm-widget': IntelligentUI } as React.ComponentProps<typeof ReactMarkdown>['components']
      }
    >
      {'````lsmui Counter\n' + props.source + '\n```'}
    </ReactMarkdown>,
  );
  expect(container.querySelector('iframe')).toBeNull();
  expect(container.querySelector('code')?.textContent).toContain(props.source);
});

test('static streaming preview is replaced on completion, stop, resume and opt-out', () => {
  mockStreaming = true;
  const { rerender, container } = render(<IntelligentUI {...props} phase="partial" />);
  const preview = container.querySelector('iframe');
  expect(screen.getByRole('status')).toBeTruthy();
  expect(screen.queryByLabelText('com_ui_stop')).toBeNull();
  rerender(<IntelligentUI {...props} />);
  const frame = container.querySelector('iframe');
  expect(frame).not.toBe(preview);
  expect(frame?.getAttribute('sandbox')).toBe('allow-scripts');
  expect(frame?.getAttribute('srcdoc')).not.toContain(props.source);
  fireEvent.click(screen.getByLabelText('com_ui_stop'));
  expect(container.querySelector('iframe')).not.toBe(frame);
  fireEvent.click(screen.getByLabelText('com_ui_run_code'));
  const running = container.querySelector('iframe');
  mockEnabled = false;
  rerender(<IntelligentUI {...props} />);
  expect(container.querySelector('iframe')).not.toBe(running);
  expect(screen.queryByLabelText('com_ui_stop')).toBeNull();
});

test('oversized apps stay as escaped source', () => {
  const { container } = render(
    <IntelligentUI {...props} source={props.source + 'x'.repeat(MAX_SOURCE)} />,
  );
  expect(container.querySelector('iframe,script')).toBeNull();
});

test('the bootstrap uses a fresh nonce and denies resource loads and form actions', () => {
  const doc = frameDocument();
  expect(doc).not.toBe(frameDocument());
  expect(doc).toContain("default-src 'none'");
  expect(doc).toContain("form-action 'none'");
  expect(doc).toContain("script-src-attr 'none'");
  expect(doc).not.toContain('allow-same-origin');
});

test('progress belongs to one local account, chat, message, part, slot and app version', () => {
  const key = progressKey('me', 'chat', 'msg', 1, '2', 'body');
  saveProgress(key, 'saved');
  expect(readProgress(key)).toBe('saved');
  for (const other of [
    progressKey('other', 'chat', 'msg', 1, '2', 'body'),
    progressKey('me', 'new', 'msg', 1, '2', 'body'),
    progressKey('me', 'chat', 'msg', 1, '2', 'edited'),
    progressKey('me', 'chat', 'msg', 1, '3', 'body'),
    progressKey(undefined, 'chat', 'msg', 1, '2', 'body'),
  ]) {
    expect(readProgress(other)).toBeNull();
  }
  saveProgress(key, 'x'.repeat(MAX_STATE + 1));
  expect(readProgress(key)).toBe('saved');
  saveProgress(key, null);
  expect(readProgress(key)).toBeNull();
});

test.each([
  ['blockquote', '> ```lsmui Demo\n> <b>Example</b>\n> ```', 1],
  ['list', '- ```lsmui Demo\n  <b>Example</b>\n  ```', 1],
  ['top level', '```lsmui Demo\n<b>Example</b>\n```', 0],
] as const)('keeps the following code index stable for a %s fence', (_, example, index) => {
  const split = createMarkdownSplitter();
  const message = example + '\n\n```python\nprint(42)\n```';
  split(example + '\n\n```python\n');
  const blocks = split(message);
  expect(blocks.map((block) => block.codeBlockCount)).toEqual([index, 1]);

  // Reopening a completed reply renders all blocks in one Markdown tree.
  const { container } = render(
    <ReactMarkdown remarkPlugins={[remarkIntelligentUI]}>{message}</ReactMarkdown>,
  );
  const code = container.querySelectorAll('pre > code');
  expect(code).toHaveLength(index + 1);
  expect(code[index].className).toBe('language-python');

  // A reference definition also forces the splitter to count the entire tree.
  const whole = split(message + '\n\n[ref]: /docs');
  expect(whole.map((block) => block.codeBlockCount)).toEqual([index + 1]);
});
