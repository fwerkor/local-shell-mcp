import { fireEvent, render, screen, waitForElementToBeRemoved } from '@testing-library/react';
import type { ChatPlanView } from 'librechat-data-provider';
import PlanStatusButton from './Button';

const mockRefetch = jest.fn();
let mockView: ChatPlanView | undefined;

jest.mock('~/data-provider', () => ({
  useChatPlanQuery: () => ({ data: mockView, refetch: mockRefetch }),
}));
jest.mock('~/hooks', () => ({
  useLocalize: () => (key: string, options?: Record<string, number>) =>
    options ? `${key} ${options.completed}/${options.total}` : key,
}));

const activePlan: ChatPlanView = {
  conversationId: 'conversation',
  plan: {
    planId: 'plan',
    objective: 'Create an elegant and useful plan overview',
    status: 'active',
    steps: [
      { id: 'one', text: 'Understand the existing design', status: 'completed' },
      {
        id: 'two',
        text: 'Build the plan overview',
        status: 'active',
        note: 'Refining the details.',
      },
      { id: 'three', text: 'Verify every interaction', status: 'pending' },
    ],
    updatedAt: 1,
  },
};

describe('PlanStatusButton', () => {
  beforeEach(() => {
    mockView = activePlan;
  });

  it('does not add header chrome to a conversation without a plan', () => {
    mockView = { conversationId: 'conversation', plan: null };
    const { container } = render(<PlanStatusButton conversationId="conversation" isSubmitting />);
    expect(container).toBeEmptyDOMElement();
  });

  it('summarizes progress and expands into the full accessible step timeline', async () => {
    render(<PlanStatusButton conversationId="conversation" isSubmitting />);
    const disclosure = screen.getByTestId('header-plan-status-button');
    expect(disclosure).toHaveAttribute('aria-expanded', 'false');
    expect(disclosure).toHaveAccessibleName(
      'com_ui_plan_title: com_ui_plan_status_active. Build the plan overview. 1/3',
    );

    fireEvent.click(disclosure);
    expect(disclosure).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByText('Create an elegant and useful plan overview')).toBeVisible();
    expect(screen.getAllByText('Build the plan overview')).toHaveLength(2);
    expect(screen.getByText('Refining the details.')).toBeVisible();
    expect(screen.getByRole('list', { name: 'com_ui_plan_steps' }).children).toHaveLength(3);
    expect(screen.getByText('Verify every interaction').closest('li')).not.toHaveAttribute(
      'aria-current',
    );

    fireEvent.click(screen.getByRole('button', { name: 'com_ui_collapse' }));
    expect(disclosure).toHaveAttribute('aria-expanded', 'false');
    await waitForElementToBeRemoved(screen.queryByRole('dialog', { name: 'com_ui_plan_title' }));
  });

  it('retains a blocked terminal snapshot and its explanatory note', () => {
    mockView = {
      ...activePlan,
      plan: {
        ...activePlan.plan!,
        status: 'blocked',
        note: 'Waiting for a decision.',
        steps: activePlan.plan!.steps.map((step) => ({ ...step, status: 'pending' })),
      },
    };
    render(<PlanStatusButton conversationId="conversation" isSubmitting={false} />);
    fireEvent.click(screen.getByTestId('header-plan-status-button'));
    expect(screen.getByText('com_ui_plan_status_blocked')).toBeVisible();
    expect(screen.getByText('Waiting for a decision.')).toBeVisible();
  });
});
