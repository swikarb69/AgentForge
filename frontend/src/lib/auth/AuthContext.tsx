import { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react';
import type { ReactNode } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { fetchSession, getLoginUrl, logoutSession, sanitizeNextPath } from '@/lib/api/auth';
import { setSessionExpiredListener } from '@/lib/api/client';
import type { AuthenticatedSessionResponse, RepositoryPermission } from '@/types/api';

interface AuthContextValue {
  session: AuthenticatedSessionResponse | null;
  isAuthenticated: boolean;
  isLoading: boolean;
  isError: boolean;
  sessionExpired: boolean;
  isAdmin: boolean;
  hasRepositoryPermission: (repositoryId: string, permission: RepositoryPermission) => boolean;
  beginLogin: (nextPath?: string) => void;
  logout: () => Promise<void>;
  refreshSession: () => Promise<void>;
  clearSessionExpiredNotice: () => void;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export const SESSION_QUERY_KEY = ['auth', 'session'] as const;

export function AuthProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const [sessionExpired, setSessionExpired] = useState(false);

  const sessionQuery = useQuery({
    queryKey: SESSION_QUERY_KEY,
    queryFn: fetchSession,
    staleTime: 60_000,
    retry: false,
  });

  useEffect(() => {
    setSessionExpiredListener(() => {
      setSessionExpired(true);
      queryClient.setQueryData(SESSION_QUERY_KEY, null);
    });
    return () => setSessionExpiredListener(null);
  }, [queryClient]);

  const beginLogin = useCallback((nextPath = '/dashboard') => {
    setSessionExpired(false);
    const url = getLoginUrl(sanitizeNextPath(nextPath, '/dashboard'));
    window.location.assign(url);
  }, []);

  const logout = useCallback(async () => {
    let oidcLogoutUrl: string | null = null;
    try {
      const response = await logoutSession('/login');
      oidcLogoutUrl = response.oidc_logout_url;
    } finally {
      setSessionExpired(false);
      queryClient.setQueryData(SESSION_QUERY_KEY, null);
      queryClient.clear();
    }
    if (oidcLogoutUrl) {
      try {
        const parsed = new URL(oidcLogoutUrl, window.location.origin);
        if (parsed.protocol === 'https:' || parsed.protocol === 'http:') {
          window.location.assign(parsed.toString());
          return;
        }
      } catch {
        // Fall through to safe local login navigation.
      }
    }
    window.location.assign('/login');
  }, [queryClient]);

  const refreshSession = useCallback(async () => {
    setSessionExpired(false);
    await queryClient.invalidateQueries({ queryKey: SESSION_QUERY_KEY });
  }, [queryClient]);

  const clearSessionExpiredNotice = useCallback(() => {
    setSessionExpired(false);
  }, []);

  const session = sessionQuery.data ?? null;
  const isAuthenticated = Boolean(session?.authenticated);
  const isAdmin = Boolean(session?.roles.includes('admin'));

  const hasRepositoryPermission = useCallback(
    (repositoryId: string, permission: RepositoryPermission): boolean => {
      if (!session) return false;
      const directPerms = session.repository_permissions[repositoryId] ?? [];
      const wildcardPerms = session.repository_permissions['*'] ?? [];
      const combined = new Set([...directPerms, ...wildcardPerms]);
      return combined.has(permission) || combined.has('admin');
    },
    [session],
  );

  const value = useMemo<AuthContextValue>(
    () => ({
      session,
      isAuthenticated,
      isLoading: sessionQuery.isPending,
      isError: sessionQuery.isError,
      sessionExpired,
      isAdmin,
      hasRepositoryPermission,
      beginLogin,
      logout,
      refreshSession,
      clearSessionExpiredNotice,
    }),
    [
      session,
      isAuthenticated,
      sessionQuery.isPending,
      sessionQuery.isError,
      sessionExpired,
      isAdmin,
      hasRepositoryPermission,
      beginLogin,
      logout,
      refreshSession,
      clearSessionExpiredNotice,
    ],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error('useAuth must be used within an AuthProvider.');
  }
  return ctx;
}
