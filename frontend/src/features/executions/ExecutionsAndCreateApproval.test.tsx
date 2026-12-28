import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { describe, expect, it } from 'vitest';
import { server } from '@/test/handlers';
import { renderApp } from '@/test/renderWithProviders';
import { PATCH_HASH } from '@/test/testFixtures';

describe('Executions, Create Approval, and Admin Mutations', () => {
  it('renders safe execution summaries and report details without exposing host workspace paths', async () => {
    const user = userEvent.setup();
    renderApp(['/executions']);

    expect(
      await screen.findByRole('heading', { name: /sandboxed executions/i }),
    ).toBeInTheDocument();
    expect(await screen.findByText('exec-1')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /details/i }));
    expect(await screen.findByText(/12\/12 passed \(0 failed\)/i)).toBeInTheDocument();
    expect(screen.queryByText(/workspace_path/i)).not.toBeInTheDocument();
  });

  it('validates SHA-256 digest and creates BFF approval request without actor_token', async () => {
    const user = userEvent.setup();
    document.cookie = 'agentforge_csrf=create-apr-csrf; path=/';

    let capturedPayload: Record<string, unknown> | null = null;
    const createdApproval = {
      approval_id: 'apr-created',
      repository_id: 'acme/core',
      release_candidate_id: 'rc-002',
      requested_by: 'usr-admin',
      status: 'pending',
      risk_level: 'medium',
      artifact_binding: {
        patch_hash: PATCH_HASH,
        plan_id: null,
        plan_hash: null,
        verification_id: null,
        verification_hash: null,
        review_id: null,
        review_hash: null,
        base_commit: null,
        target_branch: 'main',
        artifact_id: null,
        artifact_version: 1,
      },
      approval_policy: {},
      decisions: [],
      blocking_reasons: [],
      issue_id: null,
      plan_id: null,
      generation_id: null,
      execution_id: null,
      review_id: null,
      repair_id: null,
      expires_at: null,
      created_at: '2026-06-01T10:15:00Z',
      updated_at: '2026-06-01T10:15:00Z',
      metadata: {},
    };
    server.use(
      http.post('/api/v1/approval/requests', async ({ request }) => {
        capturedPayload = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json(createdApproval, { status: 201 });
      }),
      http.get('/api/v1/approval/requests/apr-created', () => HttpResponse.json(createdApproval)),
    );

    renderApp(['/approvals/new']);
    expect(
      await screen.findByRole('heading', { name: /create approval request/i }),
    ).toBeInTheDocument();

    await user.type(await screen.findByLabelText(/release candidate id/i), 'rc-002');
    await user.type(screen.getByLabelText(/patch sha-256 digest/i), 'bad-hash');
    await user.click(screen.getByRole('button', { name: /submit approval request/i }));

    expect(await screen.findByText(/must be a 64-character hex digest/i)).toBeInTheDocument();

    const hashInput = screen.getByLabelText(/patch sha-256 digest/i);
    await user.clear(hashInput);
    await user.type(hashInput, PATCH_HASH);
    await user.click(screen.getByRole('button', { name: /submit approval request/i }));

    await waitFor(() => {
      expect(capturedPayload).not.toBeNull();
      expect(capturedPayload).not.toHaveProperty('actor_token');
      expect(screen.getByRole('heading', { name: /candidate rc-002/i })).toBeInTheDocument();
    });
  });

  it('allows ADMIN to grant repository permissions from Administration page', async () => {
    const user = userEvent.setup();
    document.cookie = 'agentforge_csrf=admin-csrf; path=/';

    renderApp(['/admin']);
    expect(
      await screen.findByRole('heading', { name: /identity & acl administration/i }),
    ).toBeInTheDocument();

    const [grantActorInput] = await screen.findAllByLabelText(/target actor id/i);
    await user.type(grantActorInput!, 'usr-reviewer');
    await user.type(screen.getByLabelText(/^repository id$/i), 'acme/docs');
    await user.click(screen.getByRole('button', { name: /grant permission/i }));

    expect(
      await screen.findByText(/granted read on acme\/docs to usr-reviewer/i),
    ).toBeInTheDocument();
  });
});
