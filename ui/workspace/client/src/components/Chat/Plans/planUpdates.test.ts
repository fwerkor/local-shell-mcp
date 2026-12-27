import { isPlanToolCall } from './planUpdates';

describe('isPlanToolCall', () => {
  it('invalidates only actual plan mutations, not similarly named tools', () => {
    expect(isPlanToolCall({ name: 'plan_manage' })).toBe(true);
    expect(isPlanToolCall({ name: 'plan_manage_extra' })).toBe(false);
    expect(isPlanToolCall({ name: 'session_manage' })).toBe(false);
    expect(isPlanToolCall()).toBe(false);
  });
});
