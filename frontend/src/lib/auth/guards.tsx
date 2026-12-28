import type { ReactNode } from 'react';
import { Navigate, useLocation } from 'react-router-dom';
import { LoadingSkeleton, ErrorState } from '@/components/ui/StateViews';
import { useAuth } from '@/lib/auth/AuthContext';

export function RequireAuth({ children }: { children: ReactNode }) {
  const { isAuthenticated, isLoading, isError, refreshSession } = useAuth();
  const location = useLocation();

  if (isLoading) {
    return (
      <div className="mx-auto max-w-4xl p-6">
        <LoadingSkeleton lines={5} label="Verifying authenticated session" />
      </div>
    );
  }

  if (isError) {
    return (
      <div className="mx-auto max-w-2xl p-8">
        <ErrorState
          title="Unable to verify session"
          message="AgentForge could not contact the authentication backend."
          onRetry={() => void refreshSession()}
        />
      </div>
    );
  }

  if (!isAuthenticated) {
    const nextPath = `${location.pathname}${location.search}`;
    return <Navigate to={`/login?next=${encodeURIComponent(nextPath)}`} replace />;
  }

  return <>{children}</>;
}

export function RequireAdmin({ children }: { children: ReactNode }) {
  const { isAdmin, isLoading } = useAuth();

  if (isLoading) {
    return (
      <div className="mx-auto max-w-4xl p-6">
        <LoadingSkeleton lines={4} label="Checking administrative permissions" />
      </div>
    );
  }

  if (!isAdmin) {
    return <Navigate to="/forbidden" replace />;
  }

  return <>{children}</>;
}
