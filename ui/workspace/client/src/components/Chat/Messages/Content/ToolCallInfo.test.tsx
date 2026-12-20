import { fireEvent, render, screen } from '@testing-library/react';
import ToolCallInfo from './ToolCallInfo';

jest.mock('@librechat/client', () => ({
  useMediaQuery: () => false,
}));
jest.mock('librechat-data-provider', () => ({
  Tools: { ui_resources: 'ui_resources' },
}));
jest.mock('~/hooks', () => ({
  useLocalize: () => (key: string) => key,
  useExpandCollapse: jest.requireActual('~/hooks/Messages/useExpandCollapse').default,
  useLazyCollapseBody: jest.requireActual('~/hooks/Messages/useLazyCollapseBody').default,
}));
jest.mock('~/Providers', () => ({
  useOptionalMessagesOperations: () => ({}),
}));
jest.mock('~/components/MCPUIResource/Renderer', () => ({
  __esModule: true,
  default: () => null,
  isSupportedUIResource: () => true,
}));
jest.mock('./UIResourceCarousel', () => () => null);
jest.mock('./ToolOutput', () => ({
  OutputRenderer: ({ text }: { text: string }) => <pre>{text}</pre>,
}));
jest.mock('./ImageViewResult', () => ({
  __esModule: true,
  default: ({ output }: { output: string }) => <div data-testid="image-view-result">{output}</div>,
}));
jest.mock('~/utils', () => ({
  cn: (...classes: unknown[]) => classes.filter(Boolean).join(' '),
  handleUIAction: jest.fn(),
}));

describe('ToolCallInfo', () => {
  it('shows arguments first and mounts the result only when expanded', () => {
    render(<ToolCallInfo input='{"command":"echo hello"}' output="tool output" />);

    const argument = screen.getByText('echo hello');
    const result = screen.getByRole('button', { name: 'com_ui_result' });
    expect(
      argument.compareDocumentPosition(result) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'com_ui_parameters' })).not.toBeInTheDocument();
    expect(result).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByText('tool output')).not.toBeInTheDocument();

    fireEvent.click(result);
    expect(result).toHaveAttribute('aria-expanded', 'true');
    const output = screen.getByText('tool output');
    expect(result.compareDocumentPosition(output) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

    fireEvent.click(result);
    expect(result).toHaveAttribute('aria-expanded', 'false');
    expect(argument).toBeVisible();
    fireEvent.transitionEnd(output.parentElement!.parentElement!.parentElement!);
    expect(screen.queryByText('tool output')).not.toBeInTheDocument();
  });

  it('shows arguments for a pending call without an empty result toggle', () => {
    const { rerender } = render(<ToolCallInfo input='{"path":"/example"}' />);
    expect(screen.getByText('/example')).toBeVisible();
    expect(screen.queryByRole('button', { name: 'com_ui_result' })).not.toBeInTheDocument();

    rerender(<ToolCallInfo input='{"path":"/example"}' output="done" />);
    expect(screen.getByRole('button', { name: 'com_ui_result' })).toHaveAttribute(
      'aria-expanded',
      'false',
    );
    expect(screen.getByText('/example')).toBeVisible();
  });

  it('allows viewing a result even when there are no arguments', () => {
    render(<ToolCallInfo input="{}" output="done" />);
    fireEvent.click(screen.getByRole('button', { name: 'com_ui_result' }));
    expect(screen.getByText('done')).toBeInTheDocument();
  });

  it('renders image_view details through the image result view', () => {
    const output =
      '/tmp/ui_table_R.png (image/png, 22405 bytes)\n{"ok":true,"path":"/tmp/ui_table_R.png"}';
    render(
      <ToolCallInfo input='{"path":"/tmp/ui_table_R.png"}' output={output} toolName="image_view" />,
    );
    fireEvent.click(screen.getByRole('button', { name: 'com_ui_result' }));
    expect(screen.getByTestId('image-view-result')).toBeInTheDocument();
  });
});
