import { sessionActionConfirm, sessionLifecycleActions } from './sessionActions';

describe('session lifecycle actions', () => {
  test('offers finish and cancel only while a session is active', () => {
    expect(sessionLifecycleActions({ status: 'active', plan: null })).toEqual(['finish', 'cancel']);
    expect(sessionLifecycleActions({ status: 'active', plan: { status: 'active' } })).toEqual(['cancel']);
    expect(sessionLifecycleActions({ status: 'active', plan: { status: 'blocked' } })).toEqual(['cancel']);
    expect(sessionLifecycleActions({ status: 'completed' })).toEqual([]);
    expect(sessionLifecycleActions({ status: 'cancelled' })).toEqual([]);
    expect(sessionLifecycleActions(null)).toEqual([]);
    expect(sessionLifecycleActions({ status: 'stale' })).toEqual([]);
    expect(sessionLifecycleActions({ status: 'active', in_flight_calls: 1 })).toEqual([]);
    expect(sessionLifecycleActions({ status: 'active', plan: { status: 'active', in_flight_calls: 2 } })).toEqual([]);
    expect(sessionLifecycleActions({ status: 'active', in_flight_calls: 0 })).toEqual(['finish', 'cancel']);
  });

  test('confirms with the localized action name', () => {
    expect(sessionActionConfirm('finish', '完成', '取消', '会话')).toBe('完成 会话');
    expect(sessionActionConfirm('cancel', '完成', '取消', '会话')).toBe('取消 会话');
  });
});
