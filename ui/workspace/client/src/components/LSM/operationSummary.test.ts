import { describe, expect, test } from 'bun:test';
import { operationStatusClass, operationSummary } from './operationSummary';

describe('operation summaries', () => {
  test('lifts the session fields a person scans before the JSON', () => {
    expect(operationSummary({
      status: 'active',
      objective: 'Ship the pager',
      progress: { summary: 'Two of four steps' },
      secret: 'left in the payload',
    })).toEqual({ status: 'active', title: 'Ship the pager', note: 'Two of four steps' });
  });

  test('uses severity and operation when a session objective is absent', () => {
    expect(operationSummary({ severity: 'info', operation: 'remote.invite' })).toEqual({
      status: 'info', title: '', note: 'remote.invite',
    });
    expect(operationSummary({})).toBeNull();
    expect(operationSummary(null)).toBeNull();
  });

  test('paints live, waiting, and failed states differently', () => {
    expect(operationStatusClass('online')).toContain('text-status-success');
    expect(operationStatusClass('offline')).toContain('text-status-warning');
    expect(operationStatusClass('cancelled')).toContain('text-status-error');
    expect(operationStatusClass('completed')).toContain('text-text-secondary');
  });
});
