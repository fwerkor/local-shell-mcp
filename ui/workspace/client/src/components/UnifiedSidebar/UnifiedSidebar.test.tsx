import { fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter, useLocation, useNavigate } from 'react-router-dom';
import UnifiedSidebar from './UnifiedSidebar';
import { COLLAPSED_WIDTH, EXPANDED_MIN } from './constants';

jest.mock('@librechat/client', () => ({ useMediaQuery: () => false }), { virtual: true });
jest.mock('~/hooks/Nav/useSidebarState', () => ({
  __esModule: true,
  default: () => ({ isSmallScreen: false, expanded: true }),
}));
jest.mock('~/hooks/Nav/useSidebarToggle', () => ({
  __esModule: true,
  default: () => ({ setSidebarOpen: jest.fn() }),
}));
jest.mock('~/hooks/Nav/useUnifiedSidebarLinks', () => ({
  __esModule: true,
  default: () => [],
}));
jest.mock('~/hooks', () => ({
  useLocalize: () => (key: string) => key,
  useChatHelpers: () => ({}),
}));
jest.mock('~/Providers', () => {
  const React = require('react');
  return {
    ChatContext: React.createContext({}),
    ChatFormProvider: ({ children }: { children: React.ReactNode }) => children,
    ActivePanelProvider: ({ children }: { children: React.ReactNode }) => children,
  };
});
jest.mock('~/utils', () => ({ cn: (...args: string[]) => args.join(' ') }));
jest.mock('~/components/SidePanel/Nav', () => () => null);
jest.mock('./mobile', () => ({}));
jest.mock('./Sidebar', () => ({
  __esModule: true,
  default: ({
    expanded,
    onExpand,
  }: {
    expanded: boolean;
    onExpand: (fromToggle?: boolean) => void;
  }) => <button onClick={() => onExpand(true)}>{expanded ? 'Expanded' : 'Collapsed'}</button>,
}));

function Navigation() {
  const navigate = useNavigate();
  return (
    <>
      <span data-testid="path">{useLocation().pathname}</span>
      <button onClick={() => navigate('/control/workspace')}>Workspace</button>
      <button onClick={() => navigate('/c/new')}>Chat</button>
    </>
  );
}

describe('desktop workspace sidebar', () => {
  it.each(['/control', '/control/workspace', '/control/jobs'])(
    'uses only the icon strip on %s even when the chat sidebar is expanded',
    (path) => {
      render(
        <MemoryRouter initialEntries={[path]}>
          <UnifiedSidebar />
          <Navigation />
        </MemoryRouter>,
      );
      const sidebar = screen.getByRole('complementary');
      expect(sidebar).toHaveStyle({ width: COLLAPSED_WIDTH + 'px' });
      fireEvent.click(screen.getByRole('button', { name: 'Chat' }));
      expect(sidebar).toHaveStyle({ width: EXPANDED_MIN + 'px' });
      fireEvent.click(screen.getByRole('button', { name: 'Workspace' }));
      expect(sidebar).toHaveStyle({ width: COLLAPSED_WIDTH + 'px' });
    },
  );

  it('opens the chat page when explicitly expanding the chat sidebar from the workspace', () => {
    render(
      <MemoryRouter initialEntries={['/control/workspace']}>
        <UnifiedSidebar />
        <Navigation />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Collapsed' }));
    expect(screen.getByTestId('path')).toHaveTextContent('/c/new');
  });
});
