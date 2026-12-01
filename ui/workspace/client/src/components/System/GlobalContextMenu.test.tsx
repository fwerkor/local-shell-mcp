/* eslint-disable i18next/no-literal-string */
import { fireEvent, render, screen } from '@testing-library/react';
import GlobalContextMenu from './GlobalContextMenu';

jest.mock('~/hooks/useLocalize', () => ({
  __esModule: true,
  default: () => (key: string) => key,
}));
jest.mock('@librechat/client', () => ({
  useToastContext: () => ({ showToast: jest.fn() }),
}));

function openMenu(target: HTMLElement) {
  return fireEvent.contextMenu(target, { button: 2, clientX: 100, clientY: 100 });
}

describe('GlobalContextMenu', () => {
  it('captures ordinary areas and dismisses on Escape', () => {
    render(
      <>
        <GlobalContextMenu />
        <div>ordinary area</div>
      </>,
    );
    expect(openMenu(screen.getByText('ordinary area'))).toBe(false);
    expect(screen.getByRole('menuitem', { name: 'com_lsm_context_copy_page' })).toBeInTheDocument();
    fireEvent.keyDown(screen.getByRole('menuitem'), { key: 'Escape' });
    expect(screen.queryByRole('menu')).not.toBeInTheDocument();
  });

  it('preserves native editors and dedicated context menu handlers', () => {
    render(
      <>
        <GlobalContextMenu />
        <textarea aria-label="editor" />
        <div className="monaco-editor">
          <span>code</span>
        </div>
        <div onContextMenu={(event) => event.preventDefault()}>file</div>
        <div
          onContextMenu={(event) => {
            event.preventDefault();
            event.stopPropagation();
          }}
        >
          chat
        </div>
        <div>ordinary area</div>
      </>,
    );
    expect(openMenu(screen.getByLabelText('editor'))).toBe(true);
    expect(openMenu(screen.getByText('code'))).toBe(true);
    openMenu(screen.getByText('file'));
    expect(screen.queryByRole('menu')).not.toBeInTheDocument();
    openMenu(screen.getByText('ordinary area'));
    openMenu(screen.getByText('chat'));
    expect(screen.queryByRole('menu')).not.toBeInTheDocument();
  });

  it('reuses enabled actions in the current message only', () => {
    const run = jest.fn();
    render(
      <>
        <GlobalContextMenu />
        <div data-context-scope>
          <span>response</span>
          <button data-context-action aria-label="Copy response" onClick={run} />
          <button data-context-action aria-label="Unavailable" disabled />
        </div>
        <div data-context-scope>
          <button data-context-action aria-label="Other message" />
        </div>
      </>,
    );
    openMenu(screen.getByText('response'));
    expect(screen.queryByRole('menuitem', { name: 'Unavailable' })).not.toBeInTheDocument();
    expect(screen.queryByRole('menuitem', { name: 'Other message' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('menuitem', { name: 'Copy response' }));
    expect(run).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('menu')).not.toBeInTheDocument();
  });

  it('offers link actions only for web URLs', () => {
    render(
      <>
        <GlobalContextMenu />
        <a href="https://example.org">link</a>
        <a href="mailto:a@example.org">email</a>
      </>,
    );
    openMenu(screen.getByText('link'));
    expect(screen.getByRole('menuitem', { name: 'com_ui_copy_link' })).toBeInTheDocument();
    openMenu(screen.getByText('email'));
    expect(screen.queryByRole('menuitem', { name: 'com_ui_copy_link' })).not.toBeInTheDocument();
  });
});
