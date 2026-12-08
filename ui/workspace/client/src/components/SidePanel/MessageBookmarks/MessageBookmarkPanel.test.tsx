import { act, fireEvent, render, screen, within } from '@testing-library/react';
import MessageBookmarkPanel from './MessageBookmarkPanel';

const mockMutate = jest.fn();
const mockBookmarks = [
  {
    messageId: 'first',
    title: 'First bookmark',
    preview: '',
    conversationTitle: 'Chat',
    createdAt: '2026-01-01T00:00:00Z',
  },
  {
    messageId: 'second',
    title: 'Second bookmark',
    preview: '',
    conversationTitle: 'Chat',
    createdAt: '2026-01-01T00:00:00Z',
  },
];

jest.mock('react-router-dom', () => ({
  useNavigate: jest.fn(),
  useParams: () => ({}),
}));
jest.mock('librechat-data-provider', () => ({ QueryKeys: {} }));
jest.mock('@tanstack/react-query', () => ({ useQueryClient: jest.fn() }));
jest.mock('@librechat/client', () => ({
  Button: ({ variant, size, ...props }: React.ComponentProps<'button'> & {
    variant?: string;
    size?: string;
  }) => <button {...props} />,
  useMediaQuery: () => false,
  useToastContext: () => ({ showToast: jest.fn() }),
}));
jest.mock('~/data-provider/messageBookmarks', () => ({
  useMessageBookmarks: () => ({ data: mockBookmarks }),
  useChangeMessageBookmark: () => ({ mutate: mockMutate }),
}));
jest.mock('~/hooks', () => ({ useLocalize: () => (key: string) => key }));
jest.mock('~/hooks/Nav/useSidebarToggle', () => ({
  __esModule: true,
  default: () => ({}),
}));
jest.mock('~/hooks/Conversations/useNavigateToConvo', () => ({
  __esModule: true,
  default: () => ({}),
}));
jest.mock('~/common', () => ({ NotificationSeverity: { ERROR: 'error' } }));

function rename(bookmark: string) {
  const row = screen.getByText(bookmark).closest('button')!.parentElement!;
  fireEvent.click(within(row).getByRole('button', { name: 'com_ui_rename' }));
  return screen.getByRole('textbox', { name: 'com_ui_rename' });
}

it.each(['First bookmark', 'Second bookmark'])(
  'keeps an unsaved rename of %s open when an earlier save finishes',
  (bookmark) => {
    render(<MessageBookmarkPanel />);
    fireEvent.change(rename('First bookmark'), { target: { value: 'Saved title' } });
    fireEvent.click(screen.getByRole('button', { name: 'com_ui_save' }));
    expect(mockMutate).toHaveBeenCalledWith(
      { messageId: 'first', title: 'Saved title' },
      expect.objectContaining({ onSuccess: expect.any(Function) }),
    );

    fireEvent.click(screen.getByRole('button', { name: 'com_ui_cancel' }));
    fireEvent.change(rename(bookmark), { target: { value: 'Still editing' } });
    act(() => mockMutate.mock.calls[0][1].onSuccess());

    expect(screen.getByRole('textbox', { name: 'com_ui_rename' })).toHaveValue('Still editing');
  },
);

it('closes the current rename when its save finishes', () => {
  render(<MessageBookmarkPanel />);
  rename('First bookmark');
  fireEvent.click(screen.getByRole('button', { name: 'com_ui_save' }));
  act(() => mockMutate.mock.calls[0][1].onSuccess());

  expect(screen.queryByRole('textbox', { name: 'com_ui_rename' })).not.toBeInTheDocument();
});
