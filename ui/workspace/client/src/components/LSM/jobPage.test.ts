import { describe, expect, test } from 'bun:test';
import { jobPageLabel, jobStatusClass } from './jobPage';

describe('job list presentation', () => {
  test('shows the jobs on this page instead of a bare offset', () => {
    expect(jobPageLabel(0, 50)).toBe('1–50');
    expect(jobPageLabel(50, 12)).toBe('51–62');
    expect(jobPageLabel(0, 1)).toBe('1');
    expect(jobPageLabel(50, 0)).toBe('—');
  });

  test('colors active and failed jobs differently from finished ones', () => {
    expect(jobStatusClass('running')).toBe('text-status-success');
    expect(jobStatusClass('failed')).toBe('text-status-error');
    expect(jobStatusClass('succeeded')).toBe('text-text-secondary');
  });
});
