import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import * as RadixToast from '@radix-ui/react-toast';
import { ToastProvider } from '@librechat/client';
import DeleteMessageTurnButton from './DeleteMessageTurnButton';

jest.mock('~/hooks', () => ({
  useLocalize: () => (key: string) => key,
}));

function renderButton(disabled: boolean) {
  const user = userEvent.setup();
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <RadixToast.Provider>
        <ToastProvider>
          <DeleteMessageTurnButton
            messageId="message-id"
            conversationId="conversation-id"
            isLast={true}
            disabled={disabled}
          />
          <RadixToast.Viewport />
        </ToastProvider>
      </RadixToast.Provider>
    </QueryClientProvider>,
  );
  const button = screen.getByRole('button', { name: 'com_ui_message_turn_delete' });
  return { user, button };
}

test('keeps shared hover feedback and native disabled activation protection', async () => {
  const { user, button } = renderButton(true);
  expect(button).toBeDisabled();

  await user.hover(button);
  fireEvent.mouseMove(button.parentElement!, { screenX: 1, screenY: 1 });
  const tooltip = await screen.findByRole('tooltip', { hidden: true });
  await waitFor(() => expect(tooltip).toHaveAttribute('data-open', 'true'));
  expect(tooltip).toHaveTextContent('com_ui_message_turn_delete');
  expect(button.parentElement).toHaveClass('hover:bg-surface-hover');
  expect(button.parentElement).toHaveAttribute('tabindex', '-1');

  await user.tab();
  expect(button).not.toHaveFocus();
  await user.keyboard('{Enter} ');
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

  await user.click(button);
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
});

test('opens the same confirmation dialog when deletion is available', async () => {
  const { user, button } = renderButton(false);
  expect(button).not.toBeDisabled();

  await user.hover(button);
  fireEvent.mouseMove(button.parentElement!, { screenX: 1, screenY: 1 });
  expect(await screen.findByRole('tooltip', { hidden: true })).toHaveTextContent(
    'com_ui_message_turn_delete',
  );
  await user.click(button);
  expect(await screen.findByRole('dialog')).toBeVisible();
  expect(screen.getByText('com_ui_message_turn_delete_confirm')).toBeVisible();

  await user.click(screen.getByRole('button', { name: 'Cancel' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  await waitFor(() => expect(button).toHaveFocus());
});
