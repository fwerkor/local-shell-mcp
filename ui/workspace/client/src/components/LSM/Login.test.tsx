/** @jest-environment-options {"url":"http://localhost:3080/login?redirect_to=/c/deep-link"} */
import { render, screen } from '@testing-library/react';
import Login from './Login';
import { SESSION_KEY } from '~/utils/redirect';

jest.mock('~/hooks/useLocalize', () => ({
  __esModule: true,
  default: () => (key: string) => key,
}));

describe('LSM login', () => {
  beforeEach(() => {
    sessionStorage.clear();
  });

  it('keeps a safe post-login destination across the native sign-in hop', () => {
    render(<Login />);

    expect(screen.getByRole('link', { name: 'com_lsm_login_continue' })).toHaveAttribute(
      'href',
      '/ui/#/hosted-chat',
    );
    expect(sessionStorage.getItem(SESSION_KEY)).toBe('/c/deep-link');
  });
});
