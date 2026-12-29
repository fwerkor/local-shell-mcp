import { act, render } from '@testing-library/react';
import { RecoilRoot, useSetRecoilState } from 'recoil';
import Markdown from './Markdown';
import { getMarkdownComponents, getRemarkPlugins, getRehypePlugins } from './markdownConfig';
import store from '~/store';

const content = 'Equation $E=mc^2$';

function renderMarkdown() {
  let updateLatexParsing: (enabled: boolean) => void;
  const SetMode = () => {
    const setMode = useSetRecoilState(store.LaTeXParsing);
    updateLatexParsing = setMode;
    return null;
  };
  const view = render(
    <RecoilRoot>
      <SetMode />
      <Markdown content={content} isLatestMessage={false} />
    </RecoilRoot>,
  );
  act(() => updateLatexParsing(true));
  return { view, updateLatexParsing: (enabled: boolean) => act(() => updateLatexParsing(enabled)) };
}

describe('Markdown plugin configuration identity and updates', () => {
  it('reuses immutable plugin configurations by parsing mode', () => {
    expect(getRemarkPlugins(true)).toBe(getRemarkPlugins(true));
    expect(getRemarkPlugins(false)).toBe(getRemarkPlugins(false));
    expect(getRemarkPlugins(true)).not.toBe(getRemarkPlugins(false));
    expect(getRehypePlugins()).toBe(getRehypePlugins());
    expect(getMarkdownComponents()).toEqual(getMarkdownComponents());
  });

  it('rerenders a memoized block when the LaTeX parsing configuration changes', () => {
    const { view, updateLatexParsing } = renderMarkdown();
    expect(view.container.querySelector('.katex')).not.toBeNull();
    updateLatexParsing(false);
    expect(view.container.querySelector('.katex')).toBeNull();
    expect(view.container.textContent).toContain(content);
  });
});
