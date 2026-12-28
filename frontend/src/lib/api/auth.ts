import { apiRequest } from '@/lib/api/client';
import type {
  AuthenticatedSessionResponse,
  IdentityAuditRecord,
  LogoutResponse,
  RepositoryPermission,
  StoredUserRecord,
} from '@/types/api';

export function sanitizeNextPath(
  rawPath: string | null | undefined,
  fallback = '/dashboard',
): string {
  if (!rawPath) {
    return fallback;
  }
  const trimmed = rawPath.trim();
  if (!trimmed.startsWith('/') || trimmed.startsWith('//') || trimmed.startsWith('/\\')) {
    return fallback;
  }
  return trimmed;
}

export function getLoginUrl(nextPath = '/dashboard'): string {
  const safeNext = sanitizeNextPath(nextPath, '/dashboard');
  return `/api/v1/auth/login?next=${encodeURIComponent(safeNext)}`;
}

export async function fetchSession(): Promise<AuthenticatedSessionResponse | null> {
  try {
    return await apiRequest<AuthenticatedSessionResponse>('/api/v1/auth/session', {
      skipSessionExpiryCallback: true,
    });
  } catch (err) {
    if (err instanceof Error && 'status' in err && (err as { status: number }).status === 401) {
      return null;
    }
    throw err;
  }
}

export async function fetchCurrentUser(): Promise<AuthenticatedSessionResponse> {
  return apiRequest<AuthenticatedSessionResponse>('/api/v1/auth/me');
}

export async function logoutSession(postLogoutRedirectPath = '/login'): Promise<LogoutResponse> {
  const safePath = sanitizeNextPath(postLogoutRedirectPath, '/login');
  return apiRequest<LogoutResponse>('/api/v1/auth/logout', {
    method: 'POST',
    query: { post_logout_redirect_path: safePath },
  });
}

export async function fetchUsers(limit = 100, offset = 0): Promise<StoredUserRecord[]> {
  return apiRequest<StoredUserRecord[]>('/api/v1/auth/users', {
    query: { limit, offset },
  });
}

export async function fetchIdentityAudit(params?: {
  actor_id?: string;
  event_type?: string;
  limit?: number;
}): Promise<IdentityAuditRecord[]> {
  return apiRequest<IdentityAuditRecord[]>('/api/v1/auth/audit', {
    query: params,
  });
}

export async function grantUserPermission(
  actorId: string,
  payload: { repository_id: string; permission: RepositoryPermission },
): Promise<{ actor_id: string; repository_permissions: Record<string, string[]> }> {
  return apiRequest(`/api/v1/auth/users/${encodeURIComponent(actorId)}/permissions`, {
    method: 'POST',
    body: payload,
  });
}

export async function disableUserAccount(
  actorId: string,
  payload: { reason: string },
): Promise<{ actor_id: string; is_disabled: boolean }> {
  return apiRequest(`/api/v1/auth/users/${encodeURIComponent(actorId)}/disable`, {
    method: 'POST',
    body: payload,
  });
}

export async function linkExternalIdentity(payload: {
  target_actor_id: string;
  issuer: string;
  subject: string;
  email?: string;
  email_verified: boolean;
  provider_name: string;
}): Promise<{ linked: boolean; actor_id: string; [key: string]: unknown }> {
  return apiRequest('/api/v1/auth/identities/link', {
    method: 'POST',
    body: {
      ...payload,
      email: payload.email && payload.email.trim() ? payload.email.trim() : null,
    },
  });
}

export async function unlinkExternalIdentity(payload: {
  issuer: string;
  subject: string;
  reason: string;
}): Promise<{ status: string }> {
  return apiRequest('/api/v1/auth/identities/unlink', {
    method: 'POST',
    body: payload,
  });
}
