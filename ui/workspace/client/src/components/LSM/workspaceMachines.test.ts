import { resolveWorkspaceMachine, workspaceMachineNames } from './workspaceMachines';

describe('workspace machine selection', () => {
  it('does not invent a local machine before bootstrap or when local access is disabled', () => {
    expect(resolveWorkspaceMachine([], 'local')).toBe('');
    expect(workspaceMachineNames([])).toEqual([]);
  });

  it('selects an online remote rather than an offline machine or missing local machine', () => {
    const machines = [
      { name: 'offline', status: 'offline' },
      { name: 'remote', status: 'online' },
    ];
    expect(resolveWorkspaceMachine(machines, 'local')).toBe('remote');
  });

  it('preserves a valid explicit selection and falls back when it is removed', () => {
    const machines = [
      { name: 'local', status: 'online' },
      { name: 'remote', status: 'online' },
    ];
    expect(resolveWorkspaceMachine(machines, 'remote')).toBe('remote');
    expect(resolveWorkspaceMachine(machines.slice(0, 1), 'remote')).toBe('local');
  });
});
