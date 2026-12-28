# AgentForge Frontend ↔ Backend API Contract

Every browser request originates from the same-origin UI (`/api/v1/*`) using `credentials: 'include'`. Unsafe HTTP methods (`POST`, `PUT`, `PATCH`, `DELETE`) read the non-HttpOnly `agentforge_csrf` cookie and transmit it as `X-CSRF-Token`.

## 1. Authentication, Session & Administration (`/api/v1/auth`)

| Method & Path | Auth / ACL | Request / Query | Response Contract | UI Consumer |
| --- | --- | --- | --- | --- |
| `GET /api/v1/auth/login` | Public | `?next=/dashboard` | `302` redirect to Keycloak authorize (`oidc_auth_states`) | `LoginPage` (`beginLogin`) |
| `GET /api/v1/auth/session` | BFF Session | — | `AuthenticatedSessionResponse` or `401` | `AuthProvider` bootstrap |
| `GET /api/v1/auth/me` | Authenticated | — | `AuthenticatedSessionResponse` | `SettingsProfilePage` |
| `POST /api/v1/auth/logout` | BFF Session + CSRF | `?post_logout_redirect_path=/login` | `{ logged_out, oidc_logout_url }` | `AppShell`, `SettingsProfilePage` |
| `GET /api/v1/auth/users` | `ADMIN` role | `?limit=100&offset=0` | `StoredUserRecord[]` | `AdminPage` |
| `GET /api/v1/auth/audit` | `ADMIN` role | `?actor_id=&event_type=&limit=100` | `IdentityAuditRecord[]` | `AdminPage` |
| `POST /api/v1/auth/users/{actor_id}/permissions` | `ADMIN` + CSRF | `{ repository_id, permission }` | `{ actor_id, repository_permissions }` | `AdminPage` |
| `POST /api/v1/auth/users/{actor_id}/disable` | `ADMIN` + CSRF | `{ reason }` | `{ actor_id, is_disabled }` | `AdminPage` |
| `POST /api/v1/auth/identities/link` | `ADMIN` + CSRF | `{ target_actor_id, issuer, subject, email, email_verified, provider_name }` | `ExternalIdentityLink` | `AdminPage` |
| `POST /api/v1/auth/identities/unlink` | `ADMIN` + CSRF | `{ issuer, subject, reason }` | `{ status: "unlinked" }` | `AdminPage` |

---

## 2. Dashboard, Repositories & Executions

| Method & Path | Auth / ACL | Request / Query | Response Contract | UI Consumer |
| --- | --- | --- | --- | --- |
| `GET /api/v1/dashboard/summary` | Authenticated actor (no `X-API-Key` shared key) | — | `DashboardSummaryResponse` strictly filtered to actor's authorized repositories | `DashboardPage` |
| `GET /api/v1/repositories` | Authenticated actor | `?repository_id=` | `RepositoryDirectoryResponse` (`repositories[]`, capability flags) | `RepositoriesPage`, `WorkflowsPage`, `CreateApprovalPage`, `ApprovalsListPage` |
| `POST /api/v1/repositories/analyze` | `WRITE` ACL + CSRF | `{ path }` | `RepositoryAnalyzeResponse` | `RepositoriesPage` |
| `POST /api/v1/repositories/search` | `READ` ACL + CSRF | `{ repository_path, query, limit }` | `RepositorySearchResponse` | `RepositoriesPage` |
| `GET /api/v1/execution/summaries` | `READ` ACL per repo | — | `SafeExecutionSummary[]` (omits host workspace paths & broker metadata) | `ExecutionsPage` |
| `GET /api/v1/execution/reports/{execution_id}` | `READ` ACL | — | `VerificationReportDetail` | `ExecutionsPage` |

---

## 3. Workflows & Human Approval / Controlled Release

| Method & Path | Auth / ACL | Request / Query | Response Contract | UI Consumer |
| --- | --- | --- | --- | --- |
| `GET /api/v1/workflows` | `READ` ACL filtered | `?limit=50&offset=0&status=` | `WorkflowListResponse` | `WorkflowsPage` |
| `POST /api/v1/workflows` | `WRITE` ACL + CSRF | `{ repository_id, issue_reference, requested_by, target_branch }` | `201 WorkflowRun` | `WorkflowsPage` |
| `GET /api/v1/workflows/{id}` | `READ` ACL | — | `WorkflowRun` (`repository_reference`, `last_updated_at`, `error_summary`) | `WorkflowDetailPage` |
| `GET /api/v1/workflows/{id}/context` | `READ` ACL | — | `WorkflowContext` (`artifacts.*`) | `WorkflowDetailPage` |
| `GET /api/v1/workflows/{id}/events` | `READ` ACL | — | `WorkflowEvent[]` (`stage_type`, `timestamp`) | `WorkflowDetailPage` |
| `POST /api/v1/workflows/{id}/{pause,resume,cancel}` | `WRITE` ACL + CSRF | `{ reason?, actor? }` | Updated `WorkflowRun` | `WorkflowsPage`, `WorkflowDetailPage` |
| `GET /api/v1/approval/requests` | `READ` ACL filtered | `?repository_id=&candidate_id=&status=` | `ApprovalRequest[]` (`approval_policy`, `decisions[]`) | `ApprovalsListPage` |
| `POST /api/v1/approval/requests` | `WRITE` ACL + CSRF | `CreateApprovalPayload` (`artifact_version` integer; no `actor_token` field required under BFF cookies) | `201 ApprovalRequest` | `CreateApprovalPage` |
| `GET /api/v1/approval/requests/{id}` | `READ` ACL | — | `ApprovalRequest` | `ApprovalDetailPage` |
| `GET /api/v1/approval/requests/{id}/artifact` | `READ` ACL | — | `ApprovalArtifactResponse` (`patch_content`, `patch_sha256`, `authorized_files`, `artifact_version`) | `ApprovalDetailPage` |
| `GET /api/v1/approval/requests/{id}/readiness` | `READ` ACL | — | `ReleaseReadinessReport` (13 checks, `passed_checks[]`, `failed_checks[]`) | `ApprovalDetailPage` |
| `POST /api/v1/approval/requests/{id}/decide` | `APPROVE` or `TRIAGE` ACL + CSRF + SoD | `{ outcome, comments?, current_patch_hash?, associated_artifact_id?, associated_artifact_version? }` | Updated `ApprovalRequest` | `ApprovalDetailPage` |
| `POST /api/v1/approval/requests/{id}/revoke` | Actor/Repo ACL + CSRF | `{ reason }` | Updated `ApprovalRequest` | `ApprovalDetailPage` |
| `POST /api/v1/approval/requests/{id}/release` | `RELEASE` ACL + CSRF | `{ dry_run, commit_message?, custom_branch_name?, idempotency_key? }` | `201 ReleaseExecutionRecord` (`release_branch`, `pull_request?`, `AUTO_MERGE_ALLOWED=false`) | `ApprovalDetailPage` |
| `GET /api/v1/approval/requests/{id}/audit` | `READ` ACL | — | `AuditEventRecord[]` (`action`, `timestamp`, `event_hash`) | `ApprovalDetailPage` |
| `GET /api/v1/approval/requests/{id}/audit/verify` | `READ` ACL | — | `{ approval_id, is_valid, violations, total_events }` | `ApprovalDetailPage` |
| `GET /api/v1/approval/releases` | `READ` ACL filtered | `?repository_id=` | `ReleaseExecutionRecord[]` | `ApprovalsListPage` |
