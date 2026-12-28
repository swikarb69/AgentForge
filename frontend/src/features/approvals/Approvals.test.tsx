import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { describe, expect, it } from 'vitest';
import { server } from '@/test/handlers';
import { renderApp } from '@/test/renderWithProviders';
import { MOCK_APPROVAL, PATCH_HASH } from '@/test/testFixtures';

describe('Approvals Workflow, Diff XSS Safety, SoD, and Release Policy', () => {
  it('renders untrusted diff markup safely as escaped text without HTML injection', async () => {
    const user = userEvent.setup();
    renderApp(['/approvals/apr-001']);

    expect(await screen.findByRole('heading', { name: /candidate rc-001/i })).toBeInTheDocument();

    const diffTab = screen.getByRole('tab', { name: /artifact diff/i });
    await user.click(diffTab);

    expect(
      await screen.findByText(/# <img src=x onerror=alert\(1\)> safely escaped text/),
    ).toBeInTheDocument();
    expect(document.querySelector('img')).toBeNull();
  });

  it('enforces separation of duties when requester attempts to review own request', async () => {
    const user = userEvent.setup();
    server.use(
      http.get('/api/v1/approval/requests/:id', () =>
        HttpResponse.json({
          ...MOCK_APPROVAL,
          requested_by: 'usr-admin',
        }),
      ),
    );

    renderApp(['/approvals/apr-001']);
    await user.click(await screen.findByRole('tab', { name: /decision & release/i }));

    expect(await screen.findByText(/separation of duties enforced/i)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /submit decision/i })).not.toBeInTheDocument();
  });

  it('submits BFF approval decision with exact patch hash and X-CSRF-Token (no actor_token)', async () => {
    const user = userEvent.setup();
    document.cookie = 'agentforge_csrf=test-csrf-token-xyz; path=/';

    let receivedBody: Record<string, unknown> | null = null;
    let receivedCsrf: string | null = null;

    server.use(
      http.post('/api/v1/approval/requests/:id/decide', async ({ request }) => {
        receivedBody = (await request.json()) as Record<string, unknown>;
        receivedCsrf = request.headers.get('X-CSRF-Token');
        return HttpResponse.json({ ...MOCK_APPROVAL, status: 'approved' });
      }),
    );

    renderApp(['/approvals/apr-001']);
    await user.click(await screen.findByRole('tab', { name: /decision & release/i }));

    await user.type(screen.getByLabelText(/reviewer rationale/i), 'Verified unit tests and diff.');
    await user.click(screen.getByRole('button', { name: /submit decision/i }));

    await waitFor(() => {
      expect(receivedCsrf).toBe('test-csrf-token-xyz');
      expect(receivedBody).toMatchObject({
        outcome: 'approved',
        current_patch_hash: PATCH_HASH,
      });
      expect(receivedBody).not.toHaveProperty('actor_token');
    });
  });

  it('displays 13-point readiness checks and verifies audit hash chain integrity', async () => {
    const user = userEvent.setup();
    renderApp(['/approvals/apr-001']);

    await user.click(await screen.findByRole('tab', { name: /13-point readiness/i }));
    expect(await screen.findByText('patch_integrity')).toBeInTheDocument();
    expect(screen.getByText('no_auto_merge')).toBeInTheDocument();

    await user.click(screen.getByRole('tab', { name: /audit & integrity/i }));
    await user.click(await screen.findByRole('button', { name: /verify chain integrity/i }));
    expect(await screen.findByText(/chain verification:/i)).toBeInTheDocument();
    expect(screen.getByText(/^valid$/i)).toBeInTheDocument();
  });

  it('executes dry-run controlled release with auto_merged=false guarantee', async () => {
    const user = userEvent.setup();
    server.use(
      http.get('/api/v1/approval/requests/:id', () =>
        HttpResponse.json({ ...MOCK_APPROVAL, status: 'approved' }),
      ),
    );

    renderApp(['/approvals/apr-001']);
    await user.click(await screen.findByRole('tab', { name: /decision & release/i }));

    await user.click(screen.getByRole('button', { name: /execute dry-run validation/i }));
    expect(await screen.findByText(/release recorded: rel-001/i)).toBeInTheDocument();
    expect(screen.getByText(/auto-merged: false/i)).toBeInTheDocument();
  });
});
