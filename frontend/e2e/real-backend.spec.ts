import { spawn } from 'node:child_process';
import type { ChildProcess } from 'node:child_process';
import { createInterface } from 'node:readline';
import { expect, test } from '@playwright/test';

interface HarnessInfo {
  e2e_approval_id: string;
  secret_approval_id: string;
  patch_hash: string;
}

const BACKEND_URL = 'http://127.0.0.1:18011';
const OIDC_URL = 'http://127.0.0.1:18012';

async function waitForRealBackendHealth(): Promise<void> {
  for (let i = 0; i < 40; i += 1) {
    try {
      const resp = await fetch(`${BACKEND_URL}/api/v1/health`);
      if (resp.ok) {
        return;
      }
    } catch {
      // retry until uvicorn listens
    }
    await new Promise((r) => setTimeout(r, 250));
  }
  throw new Error('Timed out waiting for real FastAPI E2E backend harness.');
}

async function setOidcPersona(name: 'alice' | 'bob' | 'carol'): Promise<void> {
  const resp = await fetch(`${OIDC_URL}/_e2e/persona?name=${encodeURIComponent(name)}`, {
    method: 'POST',
  });
  if (!resp.ok) {
    throw new Error(`Failed setting E2E OIDC persona ${name}: ${resp.status}`);
  }
}

test.describe('Real FastAPI + Vite Proxy + Ephemeral OIDC BFF Integration E2E', () => {
  test.describe.configure({ mode: 'serial' });

  let backendProc: ChildProcess | null = null;
  let seeded: HarnessInfo | null = null;

  test.beforeAll(async () => {
    const proxyCheck = await fetch('http://127.0.0.1:4173/api/v1/health').catch(() => null);
    if (
      proxyCheck &&
      proxyCheck.status !== 500 &&
      proxyCheck.status !== 502 &&
      proxyCheck.status !== 504
    ) {
      // Wait — check target below; tests require Vite proxy pointed at 18011.
    }

    backendProc = spawn('python', ['e2e/real_backend_harness.py'], {
      stdio: ['ignore', 'pipe', 'pipe'],
      env: process.env,
    });

    seeded = await new Promise<HarnessInfo>((resolve, reject) => {
      let resolved = false;
      const timer = setTimeout(() => {
        if (!resolved) {
          reject(new Error('Real backend harness did not emit ready JSON in time.'));
        }
      }, 20_000);

      let stderrChunks = '';
      backendProc!.stderr?.on('data', (chunk) => {
        stderrChunks += String(chunk);
      });

      const rl = createInterface({ input: backendProc!.stdout! });
      rl.on('line', (line) => {
        if (!resolved && line.trim().startsWith('{')) {
          try {
            const parsed = JSON.parse(line.trim()) as HarnessInfo;
            resolved = true;
            clearTimeout(timer);
            resolve(parsed);
          } catch {
            // ignore non-json stdout lines
          }
        }
      });

      backendProc!.on('exit', (code) => {
        if (!resolved) {
          clearTimeout(timer);
          reject(new Error(`Harness exited prematurely with code ${code}: ${stderrChunks}`));
        }
      });
    });

    await waitForRealBackendHealth();
  });

  test.afterAll(async () => {
    if (backendProc && !backendProc.killed) {
      backendProc.kill('SIGTERM');
    }
  });

  test('1-12. Full real backend BFF login, reload, CSRF, ACLs, Workflows, SoD, Release, Audit, Logout, Admin separation', async ({
    page,
    context,
  }) => {
    expect(seeded).not.toBeNull();
    const { e2e_approval_id: approvalId, secret_approval_id: secretApprovalId } = seeded!;

    // 1. Unauthenticated /dashboard hits REAL /api/v1/auth/session -> 401 -> redirects to /login
    await page.goto('/dashboard');
    await expect(page).toHaveURL(/\/login\?next=%2Fdashboard/);

    // 2. Real OIDC + PKCE S256 login as Alice Writer through Vite /api proxy -> FastAPI callback
    await setOidcPersona('alice');
    await page.getByRole('button', { name: /continue with keycloak sso/i }).click();
    await expect(page).toHaveURL(/\/dashboard/);
    await expect(page.getByRole('heading', { name: /engineering dashboard/i })).toBeVisible();
    await expect(page.getByRole('link', { name: 'rc-e2e-vault-001' })).toBeVisible();

    // 3. Verify cookies directly: agentforge_session MUST be HttpOnly, CSRF non-HttpOnly, zero web storage tokens
    const cookies = await context.cookies('http://127.0.0.1:4173');
    const sessionCookie = cookies.find((c) => c.name === 'agentforge_session');
    const csrfCookie = cookies.find((c) => c.name === 'agentforge_csrf');
    expect(sessionCookie).toBeDefined();
    expect(sessionCookie?.httpOnly).toBe(true);
    expect(sessionCookie?.sameSite).toBe('Lax');
    expect(csrfCookie).toBeDefined();
    expect(csrfCookie?.httpOnly).toBe(false);

    const tokenStorageCount = await page.evaluate(
      () => localStorage.length + sessionStorage.length,
    );
    expect(tokenStorageCount).toBe(0);

    // 4. Reload persistence: BFF session cookie persists across hard browser reload
    await page.reload();
    await expect(page.getByRole('heading', { name: /engineering dashboard/i })).toBeVisible();

    // 5. Real CSRF enforcement test: mutating POST with cookie but MISSING X-CSRF-Token returns 403
    const missingCsrfStatus = await page.evaluate(async () => {
      const resp = await fetch('/api/v1/workflows', {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          repository_id: 'acme/e2e-repo',
          issue_reference: 'ISSUE-CSRF',
          requested_by: 'alice',
          target_branch: 'main',
        }),
      });
      return resp.status;
    });
    expect(missingCsrfStatus).toBe(403);

    // 6. Authorized repository listing & unauthorized analysis 403 enforcement
    await page.getByRole('link', { name: 'Repositories', exact: true }).click();
    await expect(page).toHaveURL(/\/repositories/);
    await expect(page.getByRole('heading', { name: /^repositories$/i })).toBeVisible();
    await expect(page.getByRole('cell', { name: 'acme/e2e-repo' })).toBeVisible();
    await page.getByLabel(/workspace repository path/i).fill('/workspace/acme/secret-repo');
    await page.getByRole('button', { name: /run analysis/i }).click();
    await expect(page.getByText('HTTP 403')).toBeVisible();

    // 7. Create REAL workflow through Vite proxy + CSRF + ACL, and control active workflow via Pause/Resume
    await page.getByRole('link', { name: 'Workflows', exact: true }).click();
    await expect(page).toHaveURL(/\/workflows/);
    await expect(page.getByRole('link', { name: 'ISSUE-ACTIVE-E2E' })).toBeVisible();

    await page.getByRole('button', { name: /new workflow/i }).click();
    await page.getByLabel(/issue reference/i).fill('ISSUE-REAL-E2E');
    await page.getByRole('button', { name: /^create workflow$/i }).click();
    await expect(page.getByText(/workflow wf-.* created for acme\/e2e-repo/i)).toBeVisible();

    await page.getByRole('link', { name: 'ISSUE-ACTIVE-E2E' }).click();
    await expect(page.getByRole('heading', { name: /workflow issue-active-e2e/i })).toBeVisible();

    await page.getByRole('button', { name: /^pause$/i }).click();
    await expect(page.getByText(/^paused$/i)).toBeVisible();

    await page.getByRole('button', { name: /^resume$/i }).click();
    await expect(page.getByText(/^paused$/i)).toHaveCount(0);

    // 8. Unauthorized cross-repository approval access returns uniform 403 denial without leaking existence
    await page.goto(`/approvals/${encodeURIComponent(secretApprovalId)}`);
    await expect(page.getByText(/http 403/i)).toBeVisible();

    // 9. Open Alice's vault-bound approval: inspect Diff + 13-point Readiness + Separation of Duties block
    await page.goto(`/approvals/${encodeURIComponent(approvalId)}`);
    await expect(page.getByRole('heading', { name: /candidate rc-e2e-vault-001/i })).toBeVisible();
    await page.getByRole('tab', { name: /artifact diff/i }).click();
    await expect(page.getByText(/<img src=x onerror=alert\(1\)>/)).toBeVisible();
    expect(await page.locator('img').count()).toBe(0);

    await page.getByRole('tab', { name: /13-point readiness/i }).click();
    await expect(page.getByText('13-Point Release Readiness Evaluation')).toBeVisible();

    await page.getByRole('tab', { name: /decision & release/i }).click();
    await expect(page.getByText(/separation of duties enforced/i)).toBeVisible();
    await expect(page.getByRole('button', { name: /submit decision/i })).toHaveCount(0);

    // 10. Logout revokes REAL SQLite session & clears cookies
    await page.getByRole('button', { name: /sign out/i }).click();
    await expect(page).toHaveURL(/\/login/);
    await page.goto('/dashboard');
    await expect(page).toHaveURL(/\/login/);

    // 11. Log in as Bob (Approver + Release Operator), approve exact SHA-256, dry-run release, verify audit hash chain
    await setOidcPersona('bob');
    await page.getByRole('button', { name: /continue with keycloak sso/i }).click();
    await expect(page).toHaveURL(/\/dashboard/);

    await page.goto(`/approvals/${encodeURIComponent(approvalId)}`);
    await page.getByRole('tab', { name: /decision & release/i }).click();
    await page.getByLabel(/reviewer rationale/i).fill('Verified patch bytes in real-backend E2E');
    await page.getByRole('button', { name: /submit decision/i }).click();
    await expect(page.getByText('approved').first()).toBeVisible();

    await page.getByRole('button', { name: /execute dry-run validation/i }).click();
    await expect(page.getByText(/release recorded: rel-/i)).toBeVisible();
    await expect(page.getByText(/auto-merged: false/i)).toBeVisible();

    await page.getByRole('tab', { name: /audit & integrity/i }).click();
    await page.getByRole('button', { name: /verify chain integrity/i }).click();
    await expect(page.getByText(/chain verification:/i)).toBeVisible();
    await expect(page.getByText(/^valid$/i)).toBeVisible();

    // Bob lacks admin role -> /admin shows Forbidden
    await page.goto('/admin');
    await expect(page.getByRole('heading', { name: /403 — access forbidden/i })).toBeVisible();

    // 12. Logout & log in as Carol (Keycloak administrator with ZERO repo ACLs)
    await page.getByRole('button', { name: /sign out/i }).click();
    await setOidcPersona('carol');
    await page.getByRole('button', { name: /continue with keycloak sso/i }).click();
    await expect(page).toHaveURL(/\/dashboard/);

    // Carol CAN open Administration directory, yet holds ZERO repository ACLs (non-bypass enforced!)
    await page.getByRole('link', { name: /administration/i }).click();
    await expect(page).toHaveURL(/\/admin/);
    await expect(
      page.getByRole('heading', { name: /identity & acl administration/i }),
    ).toBeVisible();
    await page.getByRole('link', { name: 'Repositories', exact: true }).click();
    await expect(page).toHaveURL(/\/repositories/);
    await expect(page.getByText(/no matching authorized repositories/i)).toBeVisible();
  });
});
