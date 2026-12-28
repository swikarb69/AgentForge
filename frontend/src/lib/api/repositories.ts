import { apiRequest } from '@/lib/api/client';
import type {
  RepositoryAnalyzeResponse,
  RepositoryDirectoryResponse,
  RepositorySearchResponse,
} from '@/types/api';

export async function fetchAuthorizedRepositories(
  repositoryId?: string,
): Promise<RepositoryDirectoryResponse> {
  return apiRequest<RepositoryDirectoryResponse>('/api/v1/repositories', {
    query: repositoryId ? { repository_id: repositoryId } : undefined,
  });
}

export async function analyzeRepository(path: string): Promise<RepositoryAnalyzeResponse> {
  return apiRequest<RepositoryAnalyzeResponse>('/api/v1/repositories/analyze', {
    method: 'POST',
    body: { path },
  });
}

export async function searchRepository(payload: {
  repository_path: string;
  query: string;
  limit?: number;
}): Promise<RepositorySearchResponse> {
  return apiRequest<RepositorySearchResponse>('/api/v1/repositories/search', {
    method: 'POST',
    body: payload,
  });
}
