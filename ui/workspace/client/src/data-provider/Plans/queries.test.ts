import type { ChatPlanView } from 'librechat-data-provider';
import { chatPlanRefetchInterval } from './queries';

const view = (status: 'active' | 'blocked' | 'completed'): ChatPlanView => ({
  conversationId: 'conversation',
  plan: {
    planId: 'plan',
    objective: 'Ship the feature',
    status,
    steps: [],
    updatedAt: 1,
  },
});

describe('chatPlanRefetchInterval', () => {
  it('follows active work and discovers a newly bound plan after submission', () => {
    expect(chatPlanRefetchInterval(view('active'), false, 0)).toBe(2_000);
    expect(chatPlanRefetchInterval(view('blocked'), true, 0)).toBe(5_000);
    expect(chatPlanRefetchInterval(view('completed'), false, 20_000, 15_000)).toBe(5_000);
    expect(chatPlanRefetchInterval(view('completed'), false, 20_000, 20_000)).toBe(60_000);
    expect(chatPlanRefetchInterval(undefined, false, 0)).toBe(60_000);
  });
});
