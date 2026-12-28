import { expect, test } from '@playwright/test';

const PATCH_HASH = 'a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90';

const ADMIN_SESSION = {
  authenticated: true,
  actor_id: 'usr-admin',
  username: 'alice.admin',
  display_name: 'Alice Governance',
  email: 'alice@example.org',
  roles: ['admin', 'approver', 'release_operator'],
  repository_permissions: {
    'acme/core': ['read', 'write', 'approve', 'release', 'admin'],
    'acme/docs': ['read'],
  },
  auth_provider: 'keycloak',
  csrf_required: true,
};

const REVIEWER_SESSION = {
  authenticated: true,
  actor_id: 'usr-reviewer',
  username: 'bob.reviewer',
  display_name: 'Bob Reviewer',
  email: 'bob@example.org',
  roles: ['approver', 'release_operator'],
  repository_permissions: {
    'acme/core': ['read', 'approve', 'release'],
  },
  auth_provider: 'keycloak',
  csrf_required: true,
};

test.describe('AgentForge Governance UI E2E', () => {
  test('1-2. Unauthenticated visitor redirects cleanly to /login without web-storage tokens', async ({
    page,
  }) => {
    await page.route('**/api/v1/auth/session', (route) =>
      route.fulfill({
        status: 401,
        contentType: 'application/json',
        body: '{"detail":"Auth required"}',
      }),
    );

    await page.goto('/dashboard');
    await expect(page).toHaveURL(/\/login\?next=%2Fdashboard/);
    await expect(page.getByRole('heading', { name: /sign in to agentforge/i })).toBeVisible();
    await expect(page.getByRole('button', { name: /continue with keycloak sso/i })).toBeVisible();

    const storageCount = await page.evaluate(() => localStorage.length + sessionStorage.length);
    expect(storageCount).toBe(0);
  });

  test('3-12. Authenticated full governance flow: Dashboard, Repositories, Workflows, Approvals Diff/Readiness/Release/Audit, Executions, Settings, Admin', async ({
    page,
    context,
  }) => {
    await context.addCookies([
      {
        name: 'agentforge_csrf',
        value: 'e2e-csrf-secret-value',
        domain: '127.0.0.1',
        path: '/',
      },
    ]);

    let approvalStatus = 'pending';
    let lastDecideCsrf: string | null = null;

    await page.route('**/api/v1/**', async (route) => {
      const url = new URL(route.request().url());
      const path = url.pathname;
      const method = route.request().method();

      if (path === '/api/v1/health') {
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: '{"status":"ok"}',
        });
      }
      if (path === '/api/v1/ready') {
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: '{"status":"ready"}',
        });
      }
      if (path === '/api/v1/auth/session' || path === '/api/v1/auth/me') {
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(ADMIN_SESSION),
        });
      }
      if (path === '/api/v1/dashboard/summary') {
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            actor: {
              actor_id: ADMIN_SESSION.actor_id,
              username: ADMIN_SESSION.username,
              display_name: ADMIN_SESSION.display_name,
              roles: ADMIN_SESSION.roles,
              auth_provider: 'keycloak',
            },
            authorized_repositories_count: 2,
            repositories: [],
            workflow_counts: {
              total: 1,
              active: 1,
              waiting_for_approval: 1,
              completed: 0,
              failed: 0,
              paused: 0,
              cancelled: 0,
            },
            recent_workflows: [
              {
                workflow_id: 'wf-001',
                repository_reference: 'acme/core',
                issue_reference: 'ISSUE-42',
                status: 'waiting_for_approval',
                current_stage: 'human_approval',
                requested_by: 'usr-requester',
                created_at: '2026-06-01T10:00:00Z',
                updated_at: '2026-06-01T10:05:00Z',
              },
            ],
            approval_counts: {
              total: 1,
              pending: approvalStatus === 'pending' ? 1 : 0,
              approved: approvalStatus === 'approved' ? 1 : 0,
              rejected: 0,
              changes_requested: 0,
              revoked: 0,
              expired: 0,
              blocked: 0,
            },
            pending_approvals:
              approvalStatus === 'pending'
                ? [
                    {
                      approval_id: 'apr-001',
                      repository_id: 'acme/core',
                      release_candidate_id: 'rc-001',
                      requested_by: 'usr-requester',
                      status: 'pending',
                      risk_level: 'medium',
                      target_branch: 'main',
                      created_at: '2026-06-01T10:05:00Z',
                    },
                  ]
                : [],
            recent_executions: [],
            recent_activity: [],
          }),
        });
      }
      if (path === '/api/v1/repositories') {
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            repositories: [
              {
                repository_id: 'acme/core',
                permissions: ['read', 'write', 'approve', 'release', 'admin'],
                can_read: true,
                can_write: true,
                can_review: false,
                can_approve: true,
                can_release: true,
              },
            ],
            has_wildcard_access: false,
          }),
        });
      }
      if (path === '/api/v1/workflows') {
        if (method === 'POST') {
          const payload = route.request().postDataJSON() as Record<string, string>;
          return route.fulfill({
            status: 201,
            contentType: 'application/json',
            body: JSON.stringify({
              workflow_id: 'wf-new',
              repository_id: payload.repository_id,
              issue_reference: payload.issue_reference,
              requested_by: payload.requested_by,
              target_branch: payload.target_branch,
              status: 'created',
              current_stage: 'intake',
              failure_reason: null,
              pause_reason: null,
              created_at: '2026-06-01T10:06:00Z',
              updated_at: '2026-06-01T10:06:00Z',
              completed_at: null,
            }),
          });
        }
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ items: [], total: 0, limit: 50, offset: 0 }),
        });
      }
      if (path === '/api/v1/approval/requests/apr-001') {
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            approval_id: 'apr-001',
            repository_id: 'acme/core',
            release_candidate_id: 'rc-001',
            requested_by: 'usr-requester',
            status: approvalStatus,
            risk_level: 'medium',
            artifact_binding: {
              patch_hash: PATCH_HASH,
              plan_id: 'plan-1',
              plan_hash: null,
              verification_id: 'exec-1',
              verification_hash: null,
              review_id: null,
              review_hash: null,
              base_commit: null,
              target_branch: 'main',
              artifact_id: 'art-1',
              artifact_version: 1,
            },
            approval_policy: { minimum_approvers: 1, separation_of_duties: true },
            decisions: [],
            blocking_reasons: [],
            issue_id: null,
            plan_id: 'plan-1',
            generation_id: 'gen-1',
            execution_id: 'exec-1',
            review_id: null,
            repair_id: null,
            expires_at: null,
            created_at: '2026-06-01T10:05:00Z',
            updated_at: '2026-06-01T10:05:00Z',
            metadata: {},
          }),
        });
      }
      if (path === '/api/v1/approval/requests/apr-001/artifact') {
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            approval_id: 'apr-001',
            repository_id: 'acme/core',
            release_candidate_id: 'rc-001',
            artifact_id: 'art-1',
            artifact_version: 1,
            artifact_type: 'patch',
            patch_sha256: PATCH_HASH,
            evidence_digest: 'e'.repeat(64),
            plan_id: 'plan-1',
            generation_id: 'gen-1',
            repair_id: null,
            authorized_files: ['app/main.py'],
            patch_content: 'diff --git a/app/main.py b/app/main.py\n+return True',
            created_at: '2026-06-01T10:04:00Z',
          }),
        });
      }
      if (path === '/api/v1/approval/requests/apr-001/readiness') {
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            candidate_id: 'rc-001',
            approval_id: 'apr-001',
            repository_id: 'acme/core',
            target_branch: 'main',
            status: 'ready',
            checks_performed: [
              {
                check_name: 'exact_patch_hash',
                passed: true,
                severity: 'critical',
                details: 'SHA-256 verified against vault.',
              },
            ],
            passed_checks: ['exact_patch_hash'],
            failed_checks: [],
            warnings: [],
            blocking_reasons: [],
            required_approvals: 1,
            obtained_approvals: 1,
            artifact_hashes: { patch_hash: PATCH_HASH },
            checked_at: '2026-06-01T10:06:00Z',
            is_release_ready: true,
          }),
        });
      }
      if (path === '/api/v1/approval/requests/apr-001/decide' && method === 'POST') {
        lastDecideCsrf = route.request().headers()['x-csrf-token'] ?? null;
        approvalStatus = 'approved';
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            approval_id: 'apr-001',
            repository_id: 'acme/core',
            release_candidate_id: 'rc-001',
            requested_by: 'usr-requester',
            status: 'approved',
            risk_level: 'medium',
            artifact_binding: {
              patch_hash: PATCH_HASH,
              plan_id: 'plan-1',
              plan_hash: null,
              verification_id: 'exec-1',
              verification_hash: null,
              review_id: null,
              review_hash: null,
              base_commit: null,
              target_branch: 'main',
              artifact_id: 'art-1',
              artifact_version: 1,
            },
            approval_policy: { minimum_approvers: 1, separation_of_duties: true },
            decisions: [],
            blocking_reasons: [],
            issue_id: null,
            plan_id: 'plan-1',
            generation_id: 'gen-1',
            execution_id: 'exec-1',
            review_id: null,
            repair_id: null,
            expires_at: null,
            created_at: '2026-06-01T10:05:00Z',
            updated_at: '2026-06-01T10:07:00Z',
            metadata: {},
          }),
        });
      }
      if (path === '/api/v1/approval/requests/apr-001/release' && method === 'POST') {
        return route.fulfill({
          status: 201,
          contentType: 'application/json',
          body: JSON.stringify({
            release_id: 'rel-e2e-1',
            candidate_id: 'rc-001',
            approval_id: 'apr-001',
            repository_id: 'acme/core',
            target_branch: 'main',
            release_branch: 'agentforge/rc-001',
            status: 'succeeded',
            commit_sha: null,
            pull_request: null,
            dry_run: true,
            executed_by: 'usr-admin',
            started_at: '2026-06-01T10:08:00Z',
            completed_at: '2026-06-01T10:08:01Z',
            error_message: null,
          }),
        });
      }
      if (path === '/api/v1/approval/requests/apr-001/audit') {
        return route.fulfill({ status: 200, contentType: 'application/json', body: '[]' });
      }
      if (path === '/api/v1/approval/requests/apr-001/audit/verify') {
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            approval_id: 'apr-001',
            is_valid: true,
            violations: [],
            total_events: 0,
          }),
        });
      }
      if (path === '/api/v1/execution/summaries') {
        return route.fulfill({ status: 200, contentType: 'application/json', body: '[]' });
      }
      if (path === '/api/v1/auth/users') {
        return route.fulfill({ status: 200, contentType: 'application/json', body: '[]' });
      }
      if (path === '/api/v1/auth/audit') {
        return route.fulfill({ status: 200, contentType: 'application/json', body: '[]' });
      }
      return route.fulfill({ status: 200, contentType: 'application/json', body: '{}' });
    });

    await page.goto('/dashboard');
    await expect(page.getByRole('heading', { name: /engineering dashboard/i })).toBeVisible();
    await expect(page.getByText('rc-001')).toBeVisible();

    await page.getByRole('link', { name: 'rc-001' }).click();
    await expect(page).toHaveURL(/\/approvals\/apr-001/);

    await page.getByRole('tab', { name: /artifact diff/i }).click();
    await expect(page.getByText('app/main.py').first()).toBeVisible();

    await page.getByRole('tab', { name: /13-point readiness/i }).click();
    await expect(page.getByText('exact_patch_hash')).toBeVisible();

    await page.getByRole('tab', { name: /decision & release/i }).click();
    await page.getByLabel(/reviewer rationale/i).fill('Approved in E2E verification');
    await page.getByRole('button', { name: /submit decision/i }).click();
    await expect(page.getByRole('button', { name: /execute dry-run validation/i })).toBeEnabled();
    expect(lastDecideCsrf).toBe('e2e-csrf-secret-value');

    await page.getByRole('button', { name: /execute dry-run validation/i }).click();
    await expect(page.getByText(/release recorded: rel-e2e-1/i)).toBeVisible();

    await page.getByRole('tab', { name: /audit & integrity/i }).click();
    await page.getByRole('button', { name: /verify chain integrity/i }).click();
    await expect(page.getByText(/chain verification:/i)).toBeVisible();

    await page.getByRole('link', { name: /profile & settings/i }).click();
    await page.getByRole('radio', { name: /dark/i }).click();
    await expect(page.locator('html')).toHaveClass(/dark/);

    await page.reload();
    await expect(page.locator('html')).toHaveClass(/dark/);

    await page.getByRole('link', { name: /administration/i }).click();
    await expect(
      page.getByRole('heading', { name: /identity & acl administration/i }),
    ).toBeVisible();
  });

  test('13-18. Non-admin sees Forbidden, mobile 390x844 has zero horizontal overflow, skip link works', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 390, height: 844 });

    await page.route('**/api/v1/**', (route) => {
      const path = new URL(route.request().url()).pathname;
      if (path === '/api/v1/auth/session' || path === '/api/v1/auth/me') {
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(REVIEWER_SESSION),
        });
      }
      if (path === '/api/v1/dashboard/summary') {
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            actor: {
              actor_id: REVIEWER_SESSION.actor_id,
              username: REVIEWER_SESSION.username,
              display_name: REVIEWER_SESSION.display_name,
              roles: REVIEWER_SESSION.roles,
              auth_provider: 'keycloak',
            },
            authorized_repositories_count: 1,
            repositories: [],
            workflow_counts: {
              total: 0,
              active: 0,
              waiting_for_approval: 0,
              completed: 0,
              failed: 0,
              paused: 0,
              cancelled: 0,
            },
            recent_workflows: [],
            approval_counts: {
              total: 0,
              pending: 0,
              approved: 0,
              rejected: 0,
              changes_requested: 0,
              revoked: 0,
              expired: 0,
              blocked: 0,
            },
            pending_approvals: [],
            recent_executions: [],
            recent_activity: [],
          }),
        });
      }
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: '{"status":"ok"}',
      });
    });

    await page.goto('/admin');
    await expect(page.getByRole('heading', { name: /403 — access forbidden/i })).toBeVisible();

    const hasHorizontalOverflow = await page.evaluate(
      () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
    );
    expect(hasHorizontalOverflow).toBe(false);

    await page.keyboard.press('Tab');
    const skipLink = page.getByRole('link', { name: /skip to main content/i });
    await expect(skipLink).toBeFocused();
  });
});
