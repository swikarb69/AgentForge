import { apiRequest } from '@/lib/api/client';
import type {
  ApprovalArtifactResponse,
  ApprovalRequest,
  AuditEventRecord,
  AuditIntegrityResponse,
  DecisionOutcome,
  ReleaseExecutionRecord,
  ReleaseReadinessReport,
  RiskLevel,
} from '@/types/api';

export interface CreateApprovalPayload {
  repository_id: string;
  release_candidate_id: string;
  risk_level: RiskLevel;
  artifact_binding: {
    patch_hash: string;
    target_branch: string;
    artifact_id?: string | null;
    artifact_version: number;
    plan_id?: string | null;
  };
  issue_id?: string | null;
  plan_id?: string | null;
  generation_id?: string | null;
  execution_id?: string | null;
  review_id?: string | null;
  repair_id?: string | null;
  metadata?: Record<string, unknown>;
}

export async function fetchApprovalRequests(params?: {
  repository_id?: string;
  candidate_id?: string;
  status?: string;
}): Promise<ApprovalRequest[]> {
  return apiRequest<ApprovalRequest[]>('/api/v1/approval/requests', { query: params });
}

export async function createApprovalRequest(
  payload: CreateApprovalPayload,
): Promise<ApprovalRequest> {
  return apiRequest<ApprovalRequest>('/api/v1/approval/requests', {
    method: 'POST',
    body: payload,
  });
}

export async function fetchApprovalDetail(approvalId: string): Promise<ApprovalRequest> {
  return apiRequest<ApprovalRequest>(`/api/v1/approval/requests/${encodeURIComponent(approvalId)}`);
}

export async function fetchApprovalArtifact(approvalId: string): Promise<ApprovalArtifactResponse> {
  return apiRequest<ApprovalArtifactResponse>(
    `/api/v1/approval/requests/${encodeURIComponent(approvalId)}/artifact`,
  );
}

export async function fetchApprovalReadiness(approvalId: string): Promise<ReleaseReadinessReport> {
  return apiRequest<ReleaseReadinessReport>(
    `/api/v1/approval/requests/${encodeURIComponent(approvalId)}/readiness`,
  );
}

export async function submitApprovalDecision(
  approvalId: string,
  payload: {
    outcome: DecisionOutcome;
    comments?: string;
    current_patch_hash?: string;
    associated_artifact_id?: string | null;
    associated_artifact_version?: number | null;
  },
): Promise<ApprovalRequest> {
  return apiRequest<ApprovalRequest>(
    `/api/v1/approval/requests/${encodeURIComponent(approvalId)}/decide`,
    {
      method: 'POST',
      body: payload,
    },
  );
}

export async function revokeApprovalRequest(
  approvalId: string,
  reason: string,
): Promise<ApprovalRequest> {
  return apiRequest<ApprovalRequest>(
    `/api/v1/approval/requests/${encodeURIComponent(approvalId)}/revoke`,
    {
      method: 'POST',
      body: { reason },
    },
  );
}

export async function executeControlledRelease(
  approvalId: string,
  payload: {
    dry_run: boolean;
    commit_message?: string;
    custom_branch_name?: string;
    idempotency_key?: string;
  },
): Promise<ReleaseExecutionRecord> {
  return apiRequest<ReleaseExecutionRecord>(
    `/api/v1/approval/requests/${encodeURIComponent(approvalId)}/release`,
    {
      method: 'POST',
      body: payload,
    },
  );
}

export async function fetchApprovalAudit(approvalId: string): Promise<AuditEventRecord[]> {
  return apiRequest<AuditEventRecord[]>(
    `/api/v1/approval/requests/${encodeURIComponent(approvalId)}/audit`,
  );
}

export async function verifyApprovalAudit(approvalId: string): Promise<AuditIntegrityResponse> {
  return apiRequest<AuditIntegrityResponse>(
    `/api/v1/approval/requests/${encodeURIComponent(approvalId)}/audit/verify`,
  );
}

export async function fetchReleases(repositoryId?: string): Promise<ReleaseExecutionRecord[]> {
  return apiRequest<ReleaseExecutionRecord[]>('/api/v1/approval/releases', {
    query: repositoryId ? { repository_id: repositoryId } : undefined,
  });
}

export async function fetchReleaseDetail(releaseId: string): Promise<ReleaseExecutionRecord> {
  return apiRequest<ReleaseExecutionRecord>(
    `/api/v1/approval/releases/${encodeURIComponent(releaseId)}`,
  );
}
