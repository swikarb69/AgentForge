import { apiRequest } from '@/lib/api/client';
import type { SystemHealthResponse } from '@/types/api';

export async function fetchHealth(): Promise<SystemHealthResponse> {
  return apiRequest<SystemHealthResponse>('/api/v1/health', {
    skipSessionExpiryCallback: true,
    timeoutMs: 5_000,
  });
}

export async function fetchReadiness(): Promise<SystemHealthResponse> {
  return apiRequest<SystemHealthResponse>('/api/v1/ready', {
    skipSessionExpiryCallback: true,
    timeoutMs: 5_000,
  });
}
