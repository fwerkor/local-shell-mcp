export type ChatPlanStatus = 'active' | 'blocked' | 'completed' | 'cancelled';

export type ChatPlanStep = {
  id: string;
  text: string;
  status: 'pending' | 'active' | 'completed' | 'skipped';
  note?: string | null;
};

/** The read-only plan belonging to a conversation, without execution internals. */
export type ChatPlan = {
  planId: string;
  objective: string;
  status: ChatPlanStatus;
  steps: ChatPlanStep[];
  note?: string | null;
  updatedAt: number;
};

export type ChatPlanView = {
  conversationId: string;
  plan: ChatPlan | null;
};
