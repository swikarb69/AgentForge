import { z } from 'zod';

export type ApprovalRole = 'requester' | 'reviewer' | 'approver' | 'admin' | 'release_operator';

export type RepositoryPermission = 'read' | 'triage' | 'write' | 'approve' | 'release' | 'admin';

export type ApprovalStatus =
  'pending' | 'approved' | 'rejected' | 'changes_requested' | 'expired' | 'revoked' | 'blocked';

export type DecisionOutcome = 'approved' | 'rejected' | 'changes_requested' | 'revoked';

export type WorkflowStatus =
  | 'created'
  | 'queued'
  | 'running'
  | 'waiting_for_approval'
  | 'paused'
  | 'retrying'
  | 'completed'
  | 'failed'
  | 'cancelling'
  | 'cancelled'
  | 'blocked';

export type RiskLevel = 'low' | 'medium' | 'high' | 'critical';

export type ThemePreference = 'light' | 'dark' | 'system';

export interface AuthenticatedSessionResponse {
  authenticated: boolean;
  actor_id: string;
  username: string;
  display_name: string;
  email: string | null;
  roles: ApprovalRole[];
  repository_permissions: Record<string, string[]>;
  auth_provider: string;
  csrf_required: boolean;
}

export interface LogoutResponse {
  logged_out: boolean;
  oidc_logout_url: string | null;
}

export interface StoredUserRecord {
  actor_id: string;
  username: string;
  display_name: string;
  email: string | null;
  email_verified: boolean;
  is_disabled: boolean;
  disabled_at: string | null;
  disabled_by: string | null;
  disabled_reason: string | null;
  roles: ApprovalRole[];
  repository_permissions: Record<string, string[]>;
  is_legacy: boolean;
  created_at: string;
  updated_at: string;
}

export interface IdentityAuditRecord {
  event_id: string;
  event_type: string;
  actor_id: string;
  issuer: string | null;
  subject: string | null;
  outcome: string;
  reason: string | null;
  metadata: Record<string, unknown>;
  created_at: string;
}

export interface AuthorizedRepositoryEntry {
  repository_id: string;
  permissions: string[];
  can_read: boolean;
  can_write: boolean;
  can_review: boolean;
  can_approve: boolean;
  can_release: boolean;
}

export interface RepositoryDirectoryResponse {
  repositories: AuthorizedRepositoryEntry[];
  has_wildcard_access: boolean;
}

export interface FileEntry {
  relative_path: string;
  file_extension: string;
  language: string;
  size_bytes: number;
  line_count: number;
  is_test: boolean;
}

export interface RepositoryAnalyzeResponse {
  repository_name: string;
  root_path: string;
  total_files: number;
  total_source_files: number;
  total_test_files: number;
  language_counts: Record<string, number>;
  files: FileEntry[];
  symbols_count: number;
  chunks_count: number;
  parse_errors: string[];
}

export interface RepositorySearchResult {
  chunk: {
    file_path: string;
    start_line: number;
    end_line: number;
    symbol_name?: string | null;
    content: string;
    language?: string;
  };
  score: number;
  matched_fields: string[];
}

export interface RepositorySearchResponse {
  query: string;
  total_matches: number;
  results: RepositorySearchResult[];
}

export interface WorkflowEvent {
  event_id: string;
  event_type: string;
  workflow_id: string;
  stage_type: string | null;
  timestamp: string;
  duration_ms: number | null;
  correlation_id: string;
  actor: string | null;
  payload: Record<string, unknown>;
  error: string | null;
}

export interface WorkflowRun {
  workflow_id: string;
  repository_reference: string;
  issue_reference: string;
  requested_by: string;
  target_branch: string;
  status: WorkflowStatus | string;
  current_stage: string | null;
  completed_stages: string[];
  failed_stage: string | null;
  error_summary: string | null;
  cancellation_reason: string | null;
  created_at: string;
  started_at: string | null;
  completed_at: string | null;
  last_updated_at: string;
  metadata?: Record<string, unknown>;
}

export interface WorkflowListResponse {
  items: WorkflowRun[];
  total: number;
  limit: number;
  offset: number;
}

export interface WorkflowArtifactReferences {
  repository_analysis_id?: string | null;
  issue_analysis_id?: string | null;
  implementation_plan_id?: string | null;
  generation_id?: string | null;
  execution_id?: string | null;
  repair_id?: string | null;
  review_id?: string | null;
  approval_id?: string | null;
  release_id?: string | null;
  release_pr_number?: number | null;
  release_pr_url?: string | null;
}

export interface WorkflowContextResponse {
  workflow_id: string;
  repository_id: string;
  issue_reference: string;
  target_branch: string;
  current_stage: string | null;
  artifacts: WorkflowArtifactReferences;
}

export interface ArtifactBinding {
  patch_hash: string;
  plan_id: string | null;
  plan_hash: string | null;
  verification_id: string | null;
  verification_hash: string | null;
  review_id: string | null;
  review_hash: string | null;
  base_commit: string | null;
  target_branch: string;
  artifact_id: string | null;
  artifact_version: number;
  evidence_digest?: string | null;
}

export interface ApprovalDecision {
  decision_id: string;
  approval_id: string;
  actor_id: string;
  actor_role: string;
  outcome: DecisionOutcome;
  reason: string | null;
  associated_review_hash: string | null;
  associated_patch_hash: string | null;
  associated_artifact_id: string | null;
  associated_artifact_version: number | null;
  timestamp: string;
  metadata?: Record<string, unknown>;
}

export interface ApprovalRequest {
  approval_id: string;
  repository_id: string;
  release_candidate_id: string;
  requested_by: string;
  status: ApprovalStatus;
  risk_level: RiskLevel;
  artifact_binding: ArtifactBinding;
  approval_policy: {
    minimum_approvers?: number;
    required_roles?: string[];
    separation_of_duties?: boolean;
    allow_self_approval?: boolean;
    [key: string]: unknown;
  };
  decisions: ApprovalDecision[];
  blocking_reasons: string[];
  issue_id: string | null;
  plan_id: string | null;
  generation_id: string | null;
  execution_id: string | null;
  review_id: string | null;
  repair_id: string | null;
  expires_at: string | null;
  created_at: string;
  updated_at: string;
  metadata: Record<string, unknown>;
}

export interface ApprovalArtifactResponse {
  approval_id: string;
  repository_id: string;
  release_candidate_id: string;
  artifact_id: string;
  artifact_version: number;
  artifact_type: string;
  patch_sha256: string;
  evidence_digest: string;
  plan_id: string | null;
  generation_id: string | null;
  repair_id: string | null;
  authorized_files: string[];
  patch_content: string;
  created_at: string;
}

export interface ReadinessCheckItem {
  check_name: string;
  passed: boolean;
  severity: string;
  details: string;
}

export interface ReleaseReadinessReport {
  candidate_id: string;
  approval_id: string | null;
  repository_id: string;
  target_branch: string;
  status: string;
  checks_performed: ReadinessCheckItem[];
  passed_checks: string[];
  failed_checks: string[];
  warnings: string[];
  blocking_reasons: string[];
  required_approvals: number;
  obtained_approvals: number;
  artifact_hashes: Record<string, string | null>;
  checked_at: string;
  is_release_ready: boolean;
}

export interface AuditEventRecord {
  event_id: string;
  approval_id: string;
  sequence: number;
  actor_id: string;
  action: string;
  timestamp: string;
  previous_state: string | null;
  new_state: string | null;
  reason: string | null;
  artifact_hashes: Record<string, string | null>;
  correlation_id: string | null;
  metadata: Record<string, unknown>;
  previous_event_hash: string;
  event_hash: string;
}

export interface AuditIntegrityResponse {
  approval_id: string;
  is_valid: boolean;
  violations: string[];
  total_events: number;
}

export interface PullRequestMetadata {
  pr_number: number;
  title: string;
  body: string;
  source_branch: string;
  target_branch: string;
  pr_url: string;
  is_merged: boolean;
  is_closed: boolean;
}

export interface ReleaseExecutionRecord {
  release_id: string;
  candidate_id: string;
  approval_id: string;
  repository_id: string;
  target_branch: string;
  release_branch: string;
  status: string;
  commit_sha: string | null;
  pull_request: PullRequestMetadata | null;
  dry_run: boolean;
  executed_by: string;
  started_at: string;
  completed_at: string | null;
  error_message: string | null;
  metadata?: Record<string, unknown>;
}

export interface TestSummary {
  total: number;
  passed: number;
  failed: number;
  skipped: number;
  errors: number;
}

export interface SafeExecutionSummary {
  execution_id: string;
  repository_id: string;
  status: string;
  execution_success: boolean;
  patch_applied: boolean;
  tests_executed: boolean;
  verification_passed: boolean;
  duration_seconds: number | null;
  test_summary: TestSummary | null;
  failures: string[];
  warnings: string[];
  created_at: string;
}

export interface VerificationReportDetail {
  execution_id: string;
  execution_success: boolean;
  patch_applied: boolean;
  tests_executed: boolean;
  verification_passed: boolean;
  failures: string[];
  warnings: string[];
  execution_result: {
    status: string;
    duration_seconds: number | null;
    test_summary: TestSummary | null;
    errors: string[];
    warnings: string[];
  } | null;
  created_at: string;
}

export interface DashboardActorSummary {
  actor_id: string;
  username: string;
  display_name: string;
  roles: ApprovalRole[];
  auth_provider: string;
}

export interface DashboardWorkflowItem {
  workflow_id: string;
  repository_reference: string;
  issue_reference: string;
  status: string;
  current_stage: string | null;
  requested_by: string;
  created_at: string;
  updated_at: string;
}

export interface DashboardApprovalItem {
  approval_id: string;
  repository_id: string;
  release_candidate_id: string;
  status: string;
  risk_level: string;
  requested_by: string;
  created_at: string;
  expires_at: string | null;
}

export interface DashboardExecutionItem {
  execution_id: string;
  repository_id: string;
  execution_success: boolean;
  patch_applied: boolean;
  tests_executed: boolean;
  verification_passed: boolean;
  failures_count: number;
  created_at: string;
}

export interface DashboardActivityItem {
  id: string;
  kind: string;
  repository_id: string;
  title: string;
  status: string;
  actor_id: string | null;
  timestamp: string;
}

export interface DashboardSummaryResponse {
  actor: DashboardActorSummary;
  authorized_repositories_count: number;
  repositories: AuthorizedRepositoryEntry[];
  workflow_counts: {
    total: number;
    active: number;
    waiting_for_approval: number;
    completed: number;
    failed: number;
    paused: number;
    cancelled: number;
  };
  recent_workflows: DashboardWorkflowItem[];
  approval_counts: {
    total: number;
    pending: number;
    approved: number;
    rejected: number;
    changes_requested: number;
    revoked: number;
    expired: number;
    blocked: number;
  };
  pending_approvals: DashboardApprovalItem[];
  recent_executions: DashboardExecutionItem[];
  recent_activity: DashboardActivityItem[];
}

export interface SystemHealthResponse {
  status: string;
  version?: string;
  service?: string;
  [key: string]: unknown;
}

export interface CreateWorkflowInput {
  repository_id: string;
  issue_reference: string;
  requested_by: string;
  target_branch: string;
}

export const CreateWorkflowSchema = z.object({
  repository_id: z.string().trim().min(1, 'Repository ID is required.'),
  issue_reference: z.string().trim().min(1, 'Issue reference is required (e.g. #42 or ISSUE-42).'),
  requested_by: z.string().trim().min(1, 'Requester identifier is required.'),
  target_branch: z.string().trim().min(1, 'Target branch is required.'),
});

export const CreateApprovalSchema = z.object({
  repository_id: z.string().trim().min(1, 'Repository ID is required.'),
  release_candidate_id: z.string().trim().min(1, 'Release candidate ID is required.'),
  target_branch: z.string().trim().min(1, 'Target branch is required.'),
  patch_hash: z
    .string()
    .trim()
    .regex(/^[a-fA-F0-9]{64}$/, 'Patch SHA-256 hash must be a 64-character hex digest.'),
  risk_level: z.enum(['low', 'medium', 'high', 'critical']),
  artifact_id: z.string().trim().optional(),
  artifact_version: z.coerce
    .number()
    .int('Artifact version must be a whole integer.')
    .min(1, 'Artifact version must be >= 1.'),
  plan_id: z.string().trim().optional(),
  generation_id: z.string().trim().optional(),
  execution_id: z.string().trim().optional(),
  review_id: z.string().trim().optional(),
  repair_id: z.string().trim().optional(),
  issue_id: z.string().trim().optional(),
});

export const DecisionSchema = z
  .object({
    outcome: z.enum(['approved', 'rejected', 'changes_requested', 'revoked']),
    comments: z.string().trim().max(2000, 'Comments must be 2000 characters or fewer.'),
    current_patch_hash: z.string().trim().optional(),
  })
  .superRefine((val, ctx) => {
    if (val.outcome === 'approved' && (!val.current_patch_hash || !val.current_patch_hash.trim())) {
      ctx.addIssue({
        code: 'custom',
        message: 'Confirmed patch SHA-256 hash is required when approving a release candidate.',
        path: ['current_patch_hash'],
      });
    }
    if (val.outcome !== 'approved' && !val.comments.trim()) {
      ctx.addIssue({
        code: 'custom',
        message: 'Review comments are required when rejecting or requesting changes.',
        path: ['comments'],
      });
    }
  });

export const ReleaseSchema = z.object({
  dry_run: z.boolean(),
  commit_message: z.string().trim().max(500).optional(),
  custom_branch_name: z.string().trim().max(200).optional(),
  idempotency_key: z.string().trim().max(128).optional(),
});

export const GrantPermissionSchema = z.object({
  repository_id: z.string().trim().min(1, 'Repository ID is required.'),
  permission: z.enum(['read', 'triage', 'write', 'approve', 'release', 'admin']),
});

export const DisableUserSchema = z.object({
  reason: z.string().trim().min(3, 'Provide a reason (minimum 3 characters).'),
});

export const LinkIdentitySchema = z.object({
  target_actor_id: z.string().trim().min(1, 'Target actor ID is required.'),
  issuer: z.string().trim().min(1, 'OIDC issuer URL is required.'),
  subject: z.string().trim().min(1, 'External subject ID is required.'),
  email: z.string().trim().email('Provide a valid email address.').optional().or(z.literal('')),
  email_verified: z.boolean(),
  provider_name: z.string().trim().min(1, 'Provider name is required.'),
});

export const UnlinkIdentitySchema = z.object({
  issuer: z.string().trim().min(1, 'Issuer is required.'),
  subject: z.string().trim().min(1, 'Subject is required.'),
  reason: z.string().trim().min(3, 'Provide an audit reason (minimum 3 characters).'),
});
