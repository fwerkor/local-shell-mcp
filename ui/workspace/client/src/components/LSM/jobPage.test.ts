import { jobPageLabel, jobStatusClass, selectedJobId } from './jobPage';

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

  test('keeps the opened job when the list moves to another page', () => {
    expect(selectedJobId('job-b', [{ job_id: 'job-c' }, { job_id: 'job-d' }])).toBe('job-b');
    expect(selectedJobId('', [{ job_id: 'job-a' }, { job_id: 'job-b' }])).toBe('job-a');
    expect(selectedJobId('', [])).toBe('');
  });
});
