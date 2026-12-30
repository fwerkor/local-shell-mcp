import React from 'react';
import { render } from '@testing-library/react';
import ReactMarkdown from 'react-markdown';
import MarkdownBlocks from './MarkdownBlocks';
import { getMarkdownComponents, getRemarkPlugins, getRehypePlugins } from './markdownConfig';

jest.mock('react-markdown', () => ({
  __esModule: true,
  default: jest.fn(({ children }) => <div>{children}</div>),
}));

const markdownMock = jest.mocked(ReactMarkdown);

describe('MarkdownBlock configuration reuse', () => {
  beforeEach(() => {
    markdownMock.mockClear();
  });

  it('does not rerender a settled block when only its hydrated hint changes', () => {
    const props = {
      content: 'First paragraph\n\nSecond paragraph',
      streaming: false,
      remarkPlugins: getRemarkPlugins(),
      rehypePlugins: getRehypePlugins(),
      components: getMarkdownComponents(),
      animate: false,
    };
    const view = render(<MarkdownBlocks {...props} hydrated={false} />);
    expect(markdownMock).toHaveBeenCalledTimes(1);

    view.rerender(
      <MarkdownBlocks {...props} components={getMarkdownComponents()} hydrated={true} />,
    );
    expect(markdownMock).toHaveBeenCalledTimes(1);
  });
});
