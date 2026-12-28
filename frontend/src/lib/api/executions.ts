import { apiRequest } from '@/lib/api/client';
import type { SafeExecutionSummary, VerificationReportDetail } from '@/types/api';

export async function fetchExecutionSummaries(): Promise<SafeExecutionSummary[]> {
  return apiRequest<SafeExecutionSummary[]>('/api/v1/execution/summaries');
}

export async function fetchExecutionReport(executionId: string): Promise<VerificationReportDetail> {
  return apiRequest<VerificationReportDetail>(
    `/api/v1/execution/reports/${encodeURIComponent(executionId)}`,
  );
}
