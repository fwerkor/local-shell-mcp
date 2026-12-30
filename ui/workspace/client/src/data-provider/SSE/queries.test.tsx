import { renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { dataService } from 'librechat-data-provider';
import type { ReactNode } from 'react';
import type { ActiveJobsResponse } from './queries';
import { shareActiveJobIds, useActiveJobIdSet } from './queries';

jest.mock('librechat-data-provider', () => {
  const actual = jest.requireActual('librechat-data-provider');
  return { ...actual, dataService: { ...actual.dataService, getActiveJobs: jest.fn() } };
});

const getActiveJobs = jest.mocked(dataService.getActiveJobs);

describe('active job list sharing', () => {
  let client: QueryClient;
  let response: ActiveJobsResponse;

  beforeEach(() => {
    client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    response = { activeJobIds: ['one', 'two'] };
    getActiveJobs.mockImplementation(async () => ({
      ...response,
      activeJobIds: [...response.activeJobIds],
    }));
  });

  afterEach(() => {
    client.clear();
    jest.clearAllMocks();
  });

  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  it('reuses the old ID array only when its ordered contents are unchanged', () => {
    const first = ['one', 'two'];
    expect(shareActiveJobIds(first, ['one', 'two'])).toBe(first);
    expect(shareActiveJobIds(first, ['two', 'one'])).toEqual(['two', 'one']);
    expect(shareActiveJobIds(first, ['one'])).toEqual(['one']);
    expect(shareActiveJobIds(undefined, ['one'])).toEqual(['one']);
    expect(shareActiveJobIds(first, undefined)).toBeUndefined();
  });

  it('shares a stable Set across consumers and unchanged polling responses', async () => {
    const { result, rerender } = renderHook(
      ({ enabled }) => [useActiveJobIdSet(enabled), useActiveJobIdSet(enabled, true)],
      { initialProps: { enabled: true }, wrapper: Wrapper },
    );
    await waitFor(() => expect(result.current[0].has('one')).toBe(true));
    expect(result.current[0]).toBe(result.current[1]);
    const first = result.current[0];

    await client.refetchQueries({ queryKey: ['activeJobs'] });
    rerender({ enabled: true });
    expect(result.current[0]).toBe(first);
    expect(result.current[1]).toBe(first);

    response = { activeJobIds: ['two', 'three'] };
    await client.refetchQueries({ queryKey: ['activeJobs'] });
    await waitFor(() => expect(result.current[0].has('three')).toBe(true));
    expect(result.current[0]).not.toBe(first);
    expect(result.current[0]).toBe(result.current[1]);
    expect(result.current[0].has('one')).toBe(false);
  });
});
