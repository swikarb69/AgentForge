import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { describe, expect, it } from 'vitest';
import { server } from '@/test/handlers';
import { renderApp } from '@/test/renderWithProviders';
import { MOCK_REVIEWER_SESSION } from '@/test/testFixtures';

describe('Authentication, Authorization Guards, and Theme Management', () => {
  it('redirects unauthenticated visitors to LoginPage and stores zero tokens in web storage', async () => {
    server.use(
      http.get('/api/v1/auth/session', () =>
        HttpResponse.json({ detail: 'Authentication required' }, { status: 401 }),
      ),
    );

    renderApp(['/dashboard']);

    expect(
      await screen.findByRole('heading', { name: /sign in to agentforge/i }),
    ).toBeInTheDocument();
    expect(localStorage.length).toBe(0);
    expect(sessionStorage.length).toBe(0);
  });

  it('renders Engineering Dashboard for authenticated session without persisting auth secrets', async () => {
    renderApp(['/dashboard']);

    expect(
      await screen.findByRole('heading', { name: /engineering dashboard/i }),
    ).toBeInTheDocument();
    expect(await screen.findByText('rc-001')).toBeInTheDocument();
    expect(localStorage.getItem('token')).toBeNull();
    expect(sessionStorage.length).toBe(0);
  });

  it('blocks non-admin users from Administration route cleanly', async () => {
    server.use(http.get('/api/v1/auth/session', () => HttpResponse.json(MOCK_REVIEWER_SESSION)));

    renderApp(['/admin']);

    expect(
      await screen.findByRole('heading', { name: /403 — access forbidden/i }),
    ).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /administration/i })).not.toBeInTheDocument();
  });

  it('persists Light/Dark/System theme changes cleanly in DOM metadata and localStorage', async () => {
    const user = userEvent.setup();
    renderApp(['/settings']);

    expect(await screen.findByRole('heading', { name: /profile & settings/i })).toBeInTheDocument();

    const darkRadio = screen.getByRole('radio', { name: /dark/i });
    await user.click(darkRadio);

    await waitFor(() => {
      expect(document.documentElement.classList.contains('dark')).toBe(true);
      expect(localStorage.getItem('agentforge-color-scheme')).toBe('dark');
    });

    const systemRadio = screen.getByRole('radio', { name: /system/i });
    await user.click(systemRadio);

    await waitFor(() => {
      expect(localStorage.getItem('agentforge-color-scheme')).toBeNull();
    });
  });

  it('renders Admin directory when actor holds admin role', async () => {
    renderApp(['/admin']);

    expect(
      await screen.findByRole('heading', { name: /identity & acl administration/i }),
    ).toBeInTheDocument();
    expect(await screen.findByText('alice.admin • Alice Governance')).toBeInTheDocument();
  });
});
