import type {
  ApprovalArtifactResponse,
  ApprovalRequest,
  AuditEventRecord,
  AuditIntegrityResponse,
  AuthenticatedSessionResponse,
  DashboardSummaryResponse,
  IdentityAuditRecord,
  ReleaseExecutionRecord,
  ReleaseReadinessReport,
  RepositoryDirectoryResponse,
  SafeExecutionSummary,
  StoredUserRecord,
  VerificationReportDetail,
  WorkflowRun,
} from '@/types/api';

export const PATCH_HASH = 'a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90';

export const MOCK_ADMIN_SESSION: AuthenticatedSessionResponse = {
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

export const MOCK_REVIEWER_SESSION: AuthenticatedSessionResponse = {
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

export const MOCK_REPOS: RepositoryDirectoryResponse = {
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
    {
      repository_id: 'acme/docs',
      permissions: ['read'],
      can_read: true,
      can_write: false,
      can_review: false,
      can_approve: false,
      can_release: false,
    },
  ],
  has_wildcard_access: false,
};

export const MOCK_WORKFLOW: WorkflowRun = {
  workflow_id: 'wf-001',
  repository_reference: 'acme/core',
  issue_reference: 'ISSUE-42',
  requested_by: 'usr-requester',
  target_branch: 'main',
  status: 'waiting_for_approval',
  current_stage: 'human_approval',
  completed_stages: ['repository_analysis', 'issue_analysis'],
  failed_stage: null,
  error_summary: null,
  cancellation_reason: null,
  created_at: '2026-06-01T10:00:00Z',
  started_at: '2026-06-01T10:00:01Z',
  completed_at: null,
  last_updated_at: '2026-06-01T10:05:00Z',
};

export const MOCK_APPROVAL: ApprovalRequest = {
  approval_id: 'apr-001',
  repository_id: 'acme/core',
  release_candidate_id: 'rc-001',
  requested_by: 'usr-requester',
  status: 'pending',
  risk_level: 'medium',
  artifact_binding: {
    patch_hash: PATCH_HASH,
    plan_id: 'plan-1',
    plan_hash: null,
    verification_id: 'exec-1',
    verification_hash: null,
    review_id: 'rev-1',
    review_hash: null,
    base_commit: 'abc1234',
    target_branch: 'main',
    artifact_id: 'art-001',
    artifact_version: 1,
  },
  approval_policy: {
    minimum_approvers: 1,
    separation_of_duties: true,
  },
  decisions: [],
  blocking_reasons: [],
  issue_id: 'ISSUE-42',
  plan_id: 'plan-1',
  generation_id: 'gen-1',
  execution_id: 'exec-1',
  review_id: 'rev-1',
  repair_id: null,
  expires_at: null,
  created_at: '2026-06-01T10:05:00Z',
  updated_at: '2026-06-01T10:05:00Z',
  metadata: {},
};

export const MOCK_ARTIFACT: ApprovalArtifactResponse = {
  approval_id: 'apr-001',
  repository_id: 'acme/core',
  release_candidate_id: 'rc-001',
  artifact_id: 'art-001',
  artifact_version: 1,
  artifact_type: 'patch',
  patch_sha256: PATCH_HASH,
  evidence_digest: 'e'.repeat(64),
  plan_id: 'plan-1',
  generation_id: 'gen-1',
  repair_id: null,
  authorized_files: ['src/health.py'],
  patch_content: [
    'diff --git a/src/health.py b/src/health.py',
    '--- a/src/health.py',
    '+++ b/src/health.py',
    '@@ -1,2 +1,3 @@',
    ' def status():',
    '+    # <img src=x onerror=alert(1)> safely escaped text',
    '     return {"ok": True}',
  ].join('\n'),
  created_at: '2026-06-01T10:04:00Z',
};

export const MOCK_READINESS: ReleaseReadinessReport = {
  candidate_id: 'rc-001',
  approval_id: 'apr-001',
  repository_id: 'acme/core',
  target_branch: 'main',
  status: 'ready',
  checks_performed: [
    {
      check_name: 'patch_integrity',
      passed: true,
      severity: 'blocking',
      details: 'Vault SHA-256 matches approved binding.',
    },
    {
      check_name: 'no_auto_merge',
      passed: true,
      severity: 'blocking',
      details: 'AUTO_MERGE_ALLOWED=false enforced.',
    },
  ],
  passed_checks: ['patch_integrity', 'no_auto_merge'],
  failed_checks: [],
  warnings: [],
  blocking_reasons: [],
  required_approvals: 1,
  obtained_approvals: 1,
  artifact_hashes: { patch_hash: PATCH_HASH },
  checked_at: '2026-06-01T10:06:00Z',
  is_release_ready: true,
};

export const MOCK_AUDIT_EVENTS: AuditEventRecord[] = [
  {
    event_id: 'evt-1',
    approval_id: 'apr-001',
    sequence: 1,
    actor_id: 'usr-requester',
    action: 'approval_requested',
    timestamp: '2026-06-01T10:05:00Z',
    previous_state: null,
    new_state: 'pending',
    reason: 'Candidate submitted',
    artifact_hashes: { patch_hash: PATCH_HASH },
    correlation_id: null,
    metadata: {},
    previous_event_hash: '0'.repeat(64),
    event_hash: 'f'.repeat(64),
  },
];

export const MOCK_AUDIT_VERIFY: AuditIntegrityResponse = {
  approval_id: 'apr-001',
  is_valid: true,
  violations: [],
  total_events: 1,
};

export const MOCK_RELEASE: ReleaseExecutionRecord = {
  release_id: 'rel-001',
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
  started_at: '2026-06-01T10:10:00Z',
  completed_at: '2026-06-01T10:10:01Z',
  error_message: null,
};

export const MOCK_EXECUTIONS: SafeExecutionSummary[] = [
  {
    execution_id: 'exec-1',
    repository_id: 'acme/core',
    status: 'completed',
    execution_success: true,
    patch_applied: true,
    tests_executed: true,
    verification_passed: true,
    duration_seconds: 3.4,
    test_summary: {
      total: 12,
      passed: 12,
      failed: 0,
      skipped: 0,
      errors: 0,
    },
    failures: [],
    warnings: [],
    created_at: '2026-06-01T10:03:00Z',
  },
];

export const MOCK_VERIFICATION_REPORT: VerificationReportDetail = {
  execution_id: 'exec-1',
  execution_success: true,
  patch_applied: true,
  tests_executed: true,
  verification_passed: true,
  failures: [],
  warnings: [],
  execution_result: {
    status: 'completed',
    duration_seconds: 3.4,
    test_summary: {
      total: 12,
      passed: 12,
      failed: 0,
      skipped: 0,
      errors: 0,
    },
    errors: [],
    warnings: [],
  },
  created_at: '2026-06-01T10:03:00Z',
};

export const MOCK_DASHBOARD: DashboardSummaryResponse = {
  actor: {
    actor_id: 'usr-admin',
    username: 'alice.admin',
    display_name: 'Alice Governance',
    roles: ['admin', 'approver', 'release_operator'],
    auth_provider: 'keycloak',
  },
  authorized_repositories_count: 2,
  repositories: MOCK_REPOS.repositories,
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
      workflow_id: MOCK_WORKFLOW.workflow_id,
      repository_reference: MOCK_WORKFLOW.repository_reference,
      issue_reference: MOCK_WORKFLOW.issue_reference,
      status: MOCK_WORKFLOW.status,
      current_stage: MOCK_WORKFLOW.current_stage,
      requested_by: MOCK_WORKFLOW.requested_by,
      created_at: MOCK_WORKFLOW.created_at,
      updated_at: MOCK_WORKFLOW.last_updated_at,
    },
  ],
  approval_counts: {
    total: 1,
    pending: 1,
    approved: 0,
    rejected: 0,
    changes_requested: 0,
    revoked: 0,
    expired: 0,
    blocked: 0,
  },
  pending_approvals: [
    {
      approval_id: MOCK_APPROVAL.approval_id,
      repository_id: MOCK_APPROVAL.repository_id,
      release_candidate_id: MOCK_APPROVAL.release_candidate_id,
      requested_by: MOCK_APPROVAL.requested_by,
      status: MOCK_APPROVAL.status,
      risk_level: MOCK_APPROVAL.risk_level,
      created_at: MOCK_APPROVAL.created_at,
      expires_at: MOCK_APPROVAL.expires_at,
    },
  ],
  recent_executions: [
    {
      execution_id: 'exec-1',
      repository_id: 'acme/core',
      execution_success: true,
      patch_applied: true,
      tests_executed: true,
      verification_passed: true,
      failures_count: 0,
      created_at: '2026-06-01T10:03:00Z',
    },
  ],
  recent_activity: [
    {
      id: 'appr:apr-001',
      kind: 'approval',
      repository_id: 'acme/core',
      title: 'Approval rc-001',
      status: 'pending',
      actor_id: 'usr-requester',
      timestamp: '2026-06-01T10:05:00Z',
    },
  ],
};

export const MOCK_USERS: StoredUserRecord[] = [
  {
    actor_id: 'usr-admin',
    username: 'alice.admin',
    display_name: 'Alice Governance',
    email: 'alice@example.org',
    email_verified: true,
    is_disabled: false,
    disabled_at: null,
    disabled_by: null,
    disabled_reason: null,
    roles: ['admin', 'approver', 'release_operator'],
    repository_permissions: {
      'acme/core': ['read', 'write', 'approve', 'release', 'admin'],
    },
    is_legacy: false,
    created_at: '2026-06-01T09:00:00Z',
    updated_at: '2026-06-01T09:00:00Z',
  },
];

export const MOCK_IDENTITY_AUDIT: IdentityAuditRecord[] = [
  {
    event_id: 'id-evt-1',
    event_type: 'login_succeeded',
    actor_id: 'usr-admin',
    issuer: 'http://localhost:8080/realms/agentforge',
    subject: 'sub-alice',
    outcome: 'allowed',
    reason: 'OIDC PKCE login verified',
    metadata: {},
    created_at: '2026-06-01T09:30:00Z',
  },
];
