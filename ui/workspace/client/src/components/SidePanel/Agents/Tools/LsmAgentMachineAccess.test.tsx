import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { FormProvider, useForm, useFormContext } from 'react-hook-form';
import { request } from 'librechat-data-provider';
import { getDefaultAgentFormValues } from '~/utils/forms';
import LsmAgentMachineAccess from './LsmAgentMachineAccess';

jest.mock('librechat-data-provider', () => ({ request: { get: jest.fn() } }));
jest.mock('~/hooks', () => ({ useLocalize: () => (key: string) => key }));

function Form({ legacy }: { legacy: boolean }) {
  const methods = useForm({
    defaultValues: { machine_permissions: legacy ? undefined : {}, machine_default_permission: legacy ? undefined : getDefaultAgentFormValues().machine_default_permission, tools: ['run_shell'] },
  });
  return (
    <FormProvider {...methods}>
      <LsmAgentMachineAccess />
      <Value />
    </FormProvider>
  );
}

function Value() {
  const { watch } = useFormContext();
  return <output data-testid="policy">{JSON.stringify(watch('machine_permissions'))}</output>;
}

function mount(legacy: boolean) {
  const query = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={query}><Form legacy={legacy} /></QueryClientProvider>);
}

beforeEach(() => {
  (request.get as jest.Mock).mockResolvedValue({ machines: [{ name: 'local', status: 'online' }] });
});

test('legacy tool grants are visible and cannot silently become machine grants', async () => {
  mount(true);
  expect(await screen.findByText('com_lsm_agent_machine_legacy')).toBeInTheDocument();
  expect(screen.getByLabelText('local com_lsm_agent_machine_access')).toBeDisabled();
  fireEvent.click(screen.getByText('com_lsm_agent_machine_revoke'));
  await waitFor(() => expect(screen.getByTestId('policy')).toHaveTextContent('{}'));
  expect(screen.getByLabelText('local com_lsm_agent_machine_access')).not.toBeDisabled();
});

test('new agents inherit by default and retain explicit overrides', async () => {
  mount(false);
  const picker = await screen.findByLabelText('local com_lsm_agent_machine_access');
  expect(picker).toHaveValue('inherit');
  const defaultPicker = screen.getByLabelText('com_lsm_agent_machine_default');
  expect(defaultPicker).toHaveValue('inherit');
  fireEvent.change(picker, { target: { value: 'write' } });
  fireEvent.change(defaultPicker, { target: { value: 'read' } });
  expect(picker).toHaveValue('write');
  expect(screen.getByTestId('policy')).toHaveTextContent('{"local":"write"}');
  fireEvent.change(picker, { target: { value: 'inherit' } });
  expect(screen.getByTestId('policy')).toHaveTextContent('{}');
  expect(screen.queryByText('com_lsm_agent_machine_legacy')).not.toBeInTheDocument();
});

test('local is present and first even if an older server omits it', async () => {
  (request.get as jest.Mock).mockResolvedValue({ machines: [{ name: 'aia1', status: 'online' }] });
  mount(false);
  await screen.findByLabelText('aia1 com_lsm_agent_machine_access');
  const pickers = screen.getAllByRole('combobox').filter((picker) => picker !== screen.getByLabelText('com_lsm_agent_machine_default'));
  expect(pickers[0]).toHaveAccessibleName('local com_lsm_agent_machine_access');
  fireEvent.change(pickers[0], { target: { value: 'none' } });
  expect(screen.getByTestId('policy')).toHaveTextContent('{"local":"none"}');
});

test('inherits global permissions without replacing explicit machine overrides', async () => {
  mount(false);
  const picker = await screen.findByLabelText('local com_lsm_agent_machine_access');
  const defaults = screen.getByLabelText('com_lsm_agent_machine_default');
  fireEvent.change(picker, { target: { value: 'read' } });
  fireEvent.change(defaults, { target: { value: 'inherit' } });
  expect(defaults).toHaveValue('inherit');
  expect(picker).toHaveValue('read');
  expect(screen.getByTestId('policy')).toHaveTextContent('{"local":"read"}');
  fireEvent.change(picker, { target: { value: 'inherit' } });
  expect(picker).toHaveValue('inherit');
  expect(screen.getByTestId('policy')).toHaveTextContent('{}');
  expect(screen.getAllByText('com_lsm_agent_machine_inherit_global')).toHaveLength(2);
});
