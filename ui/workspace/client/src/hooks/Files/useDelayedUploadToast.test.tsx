import { act, renderHook } from '@testing-library/react';
import { useDelayedUploadToast } from './useDelayedUploadToast';

const mockShowToast = jest.fn();
jest.mock('@librechat/client', () => ({ useToastContext: () => ({ showToast: mockShowToast }) }));
jest.mock('~/hooks', () => ({ useLocalize: () => () => 'Upload is taking longer than expected' }));

beforeEach(() => jest.useFakeTimers());
afterEach(() => jest.useRealTimers());

it('warns only after the upload has been pending for 15 seconds', () => {
  const { result } = renderHook(useDelayedUploadToast);
  act(() => result.current.startUploadTimer('file-1', 'screenshot.png'));

  act(() => jest.advanceTimersByTime(14_999));
  expect(mockShowToast).not.toHaveBeenCalled();

  act(() => jest.advanceTimersByTime(1));
  expect(mockShowToast).toHaveBeenCalledTimes(1);
  expect(mockShowToast).toHaveBeenCalledWith(expect.objectContaining({ status: 'warning' }));
});

it('does not warn if the upload finishes before the threshold', () => {
  const { result } = renderHook(useDelayedUploadToast);
  act(() => result.current.startUploadTimer('file-1', 'screenshot.png'));

  act(() => jest.advanceTimersByTime(10_000));
  act(() => result.current.clearUploadTimer('file-1'));
  act(() => jest.advanceTimersByTime(5_000));
  expect(mockShowToast).not.toHaveBeenCalled();
});
