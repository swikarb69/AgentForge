import { http, HttpResponse } from 'msw';
import { setupServer } from 'msw/node';
import {
  MOCK_ADMIN_SESSION,
  MOCK_APPROVAL,
  MOCK_ARTIFACT,
  MOCK_AUDIT_EVENTS,
  MOCK_AUDIT_VERIFY,
  MOCK_DASHBOARD,
  MOCK_EXECUTIONS,
  MOCK_IDENTITY_AUDIT,
  MOCK_READINESS,
  MOCK_RELEASE,
  MOCK_REPOS,
  MOCK_USERS,
  MOCK_VERIFICATION_REPORT,
  MOCK_WORKFLOW,
} from './testFixtures';

export const defaultHandlers = [
  http.get('/api/v1/health', () => HttpResponse.json({ status: 'ok', service: 'agentforge' })),
  http.get('/api/v1/ready', () => HttpResponse.json({ status: 'ready' })),
  http.get('/api/v1/auth/session', () => HttpResponse.json(MOCK_ADMIN_SESSION)),
  http.get('/api/v1/auth/me', () => HttpResponse.json(MOCK_ADMIN_SESSION)),
  http.post('/api/v1/auth/logout', () =>
    HttpResponse.json({ logged_out: true, oidc_logout_url: null }),
  ),
  http.get('/api/v1/auth/users', () => HttpResponse.json(MOCK_USERS)),
  http.get('/api/v1/auth/audit', () => HttpResponse.json(MOCK_IDENTITY_AUDIT)),
  http.post('/api/v1/auth/users/:actorId/permissions', ({ params }) =>
    HttpResponse.json({
      actor_id: String(params.actorId),
      repository_permissions: { 'acme/docs': ['read'] },
    }),
  ),
  http.post('/api/v1/auth/users/:actorId/disable', ({ params }) =>
    HttpResponse.json({
      actor_id: String(params.actorId),
      is_disabled: true,
    }),
  ),
  http.post('/api/v1/auth/identities/link', () =>
    HttpResponse.json({
      link_id: 'lnk-1',
      actor_id: 'usr-admin',
      issuer: 'http://localhost:8080/realms/agentforge',
      subject: 'sub-alice',
      provider_name: 'keycloak',
      email_verified: true,
      linked_by: 'usr-admin',
      linked_at: '2026-06-01T09:00:00Z',
      is_active: true,
    }),
  ),
  http.post('/api/v1/auth/identities/unlink', () => HttpResponse.json({ status: 'unlinked' })),
  http.get('/api/v1/dashboard/summary', () => HttpResponse.json(MOCK_DASHBOARD)),
  http.get('/api/v1/repositories', () => HttpResponse.json(MOCK_REPOS)),
  http.get('/api/v1/workflows', () =>
    HttpResponse.json({ items: [MOCK_WORKFLOW], total: 1, limit: 50, offset: 0 }),
  ),
  http.post('/api/v1/workflows', async ({ request }) => {
    const body = (await request.json()) as Record<string, string>;
    return HttpResponse.json(
      {
        ...MOCK_WORKFLOW,
        workflow_id: 'wf-created',
        repository_reference: body.repository_id,
        issue_reference: body.issue_reference,
        target_branch: body.target_branch,
      },
      { status: 201 },
    );
  }),
  http.get('/api/v1/workflows/:id', () => HttpResponse.json(MOCK_WORKFLOW)),
  http.get('/api/v1/workflows/:id/context', () =>
    HttpResponse.json({
      workflow_id: MOCK_WORKFLOW.workflow_id,
      repository_id: MOCK_WORKFLOW.repository_reference,
      issue_reference: MOCK_WORKFLOW.issue_reference,
      target_branch: MOCK_WORKFLOW.target_branch,
      current_stage: MOCK_WORKFLOW.current_stage,
      artifacts: {
        approval_id: MOCK_APPROVAL.approval_id,
        implementation_plan_id: 'plan-1',
        generation_id: 'gen-1',
        execution_id: 'exec-1',
      },
    }),
  ),
  http.get('/api/v1/workflows/:id/events', () => HttpResponse.json([])),
  http.post('/api/v1/workflows/:id/pause', () =>
    HttpResponse.json({ ...MOCK_WORKFLOW, status: 'paused' }),
  ),
  http.post('/api/v1/workflows/:id/resume', () =>
    HttpResponse.json({ ...MOCK_WORKFLOW, status: 'running' }),
  ),
  http.post('/api/v1/workflows/:id/cancel', () =>
    HttpResponse.json({ ...MOCK_WORKFLOW, status: 'cancelled' }),
  ),
  http.get('/api/v1/execution/summaries', () => HttpResponse.json(MOCK_EXECUTIONS)),
  http.get('/api/v1/execution/reports/:id', () => HttpResponse.json(MOCK_VERIFICATION_REPORT)),
  http.get('/api/v1/approval/requests', () => HttpResponse.json([MOCK_APPROVAL])),
  http.post('/api/v1/approval/requests', () => HttpResponse.json(MOCK_APPROVAL, { status: 201 })),
  http.get('/api/v1/approval/requests/:id', () => HttpResponse.json(MOCK_APPROVAL)),
  http.get('/api/v1/approval/requests/:id/artifact', () => HttpResponse.json(MOCK_ARTIFACT)),
  http.get('/api/v1/approval/requests/:id/readiness', () => HttpResponse.json(MOCK_READINESS)),
  http.get('/api/v1/approval/requests/:id/audit', () => HttpResponse.json(MOCK_AUDIT_EVENTS)),
  http.get('/api/v1/approval/requests/:id/audit/verify', () =>
    HttpResponse.json(MOCK_AUDIT_VERIFY),
  ),
  http.post('/api/v1/approval/requests/:id/decide', () =>
    HttpResponse.json({ ...MOCK_APPROVAL, status: 'approved' }),
  ),
  http.post('/api/v1/approval/requests/:id/revoke', () =>
    HttpResponse.json({ ...MOCK_APPROVAL, status: 'revoked' }),
  ),
  http.post('/api/v1/approval/requests/:id/release', () =>
    HttpResponse.json(MOCK_RELEASE, { status: 201 }),
  ),
  http.get('/api/v1/approval/releases', () => HttpResponse.json([MOCK_RELEASE])),
];

export const server = setupServer(...defaultHandlers);
