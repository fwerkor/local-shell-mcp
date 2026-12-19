import { render, screen } from '@testing-library/react';
import { FormProvider, useForm } from 'react-hook-form';
import type { AgentForm } from '~/common';
import OrchestrationHub from './OrchestrationHub';

jest.mock('~/hooks', () => ({
  useLocalize:
    () =>
    (key: string, values?: Record<string, string | number>) =>
      values ? `${key}:${JSON.stringify(values)}` : key,
}));

jest.mock('~/Providers', () => ({
  useAgentPanelContext: () => ({
    agentsConfig: {
      capabilities: ['subagents', 'chain'],
      maxSubagents: 10,
    },
  }),
  useAgentsMapContext: () =>
    Object.fromEntries([
      ['current', { id: 'current', name: 'Current' }],
      ...Array.from({ length: 12 }, (_, index) => {
        const id = `agent-${index + 1}`;
        return [id, { id, name: `Agent ${index + 1}` }];
      }),
    ]),
}));

jest.mock('~/components/Share/MessageIcon', () => ({
  __esModule: true,
  default: () => <span data-testid="agent-icon" />,
}));

const tenIds = Array.from({ length: 10 }, (_, index) => `agent-${index + 1}`);

function HubForm() {
  const methods = useForm<AgentForm>({
    defaultValues: {
      id: 'current',
      subagents: { enabled: true, allowSelf: true, agent_ids: tenIds },
      edges: tenIds.map((id) => ({ from: 'current', to: id, edgeType: 'handoff' as const })),
      agent_ids: tenIds,
    },
  });
  return (
    <FormProvider {...methods}>
      <OrchestrationHub currentAgentId="current" />
    </FormProvider>
  );
}

test('orchestration settings omit beta badges and keep add controls after ten agents', () => {
  render(<HubForm />);

  expect(screen.getByText('com_ui_agent_orchestration')).toBeInTheDocument();
  expect(screen.queryByText('com_ui_beta')).not.toBeInTheDocument();
  expect(screen.queryByText(/\d+\s*\/\s*10/)).not.toBeInTheDocument();
  expect(screen.queryByText(/com_ui_agent_subagents_max/)).not.toBeInTheDocument();
  expect(screen.queryByText(/com_ui_agent_handoff_max/)).not.toBeInTheDocument();
  expect(screen.queryByText(/com_ui_agent_chain_max/)).not.toBeInTheDocument();

  expect(screen.getByRole('combobox', { name: 'com_ui_agent_subagents_add' })).toBeEnabled();
  const addButtons = screen.getAllByRole('combobox', {
    name: 'com_ui_agent_var:{"0":"com_ui_add"}',
  });
  expect(addButtons).toHaveLength(2);
  expect(addButtons[0]).toHaveTextContent('com_ui_agent_handoff_add');
  expect(addButtons[0]).toBeEnabled();
  expect(addButtons[1]).toBeEnabled();
});
