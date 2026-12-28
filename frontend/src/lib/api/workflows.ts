import { apiRequest } from '@/lib/api/client';
import type {
  CreateWorkflowInput,
  WorkflowContextResponse,
  WorkflowEvent,
  WorkflowListResponse,
  WorkflowRun,
} from '@/types/api';

export async function fetchWorkflows(params?: {
  limit?: number;
  offset?: number;
  status?: string;
}): Promise<WorkflowListResponse> {
  return apiRequest<WorkflowListResponse>('/api/v1/workflows', { query: params });
}

export async function createWorkflow(payload: CreateWorkflowInput): Promise<WorkflowRun> {
  return apiRequest<WorkflowRun>('/api/v1/workflows', {
    method: 'POST',
    body: payload,
  });
}

export async function fetchWorkflow(workflowId: string): Promise<WorkflowRun> {
  return apiRequest<WorkflowRun>(`/api/v1/workflows/${encodeURIComponent(workflowId)}`);
}

export async function fetchWorkflowContext(workflowId: string): Promise<WorkflowContextResponse> {
  return apiRequest<WorkflowContextResponse>(
    `/api/v1/workflows/${encodeURIComponent(workflowId)}/context`,
  );
}

export async function fetchWorkflowEvents(workflowId: string): Promise<WorkflowEvent[]> {
  return apiRequest<WorkflowEvent[]>(`/api/v1/workflows/${encodeURIComponent(workflowId)}/events`);
}

export async function pauseWorkflow(
  workflowId: string,
  payload: { reason?: string; actor?: string } = {},
): Promise<WorkflowRun> {
  return apiRequest<WorkflowRun>(`/api/v1/workflows/${encodeURIComponent(workflowId)}/pause`, {
    method: 'POST',
    body: payload,
  });
}

export async function resumeWorkflow(
  workflowId: string,
  payload: { reason?: string; actor?: string } = {},
): Promise<WorkflowRun> {
  return apiRequest<WorkflowRun>(`/api/v1/workflows/${encodeURIComponent(workflowId)}/resume`, {
    method: 'POST',
    body: payload,
  });
}

export async function cancelWorkflow(
  workflowId: string,
  payload: { reason?: string; actor?: string } = {},
): Promise<WorkflowRun> {
  return apiRequest<WorkflowRun>(`/api/v1/workflows/${encodeURIComponent(workflowId)}/cancel`, {
    method: 'POST',
    body: payload,
  });
}
