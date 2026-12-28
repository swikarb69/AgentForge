import { apiRequest } from '@/lib/api/client';
import type { DashboardSummaryResponse } from '@/types/api';

export async function fetchDashboardSummary(): Promise<DashboardSummaryResponse> {
  return apiRequest<DashboardSummaryResponse>('/api/v1/dashboard/summary');
}
