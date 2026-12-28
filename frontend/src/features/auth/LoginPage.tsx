import { Navigate, useSearchParams } from 'react-router-dom';
import { Lock, Monitor, Moon, ShieldCheck, Sun } from 'lucide-react';
import { sanitizeNextPath } from '@/lib/api/auth';
import { useAuth } from '@/lib/auth/AuthContext';
import { useTheme } from '@/lib/theme/ThemeProvider';

export function LoginPage() {
  const { isAuthenticated, isLoading, beginLogin, sessionExpired } = useAuth();
  const { preference, cycleTheme } = useTheme();
  const [searchParams] = useSearchParams();

  const nextPath = sanitizeNextPath(searchParams.get('next'), '/dashboard');
  const authError = searchParams.get('error');

  if (!isLoading && isAuthenticated) {
    return <Navigate to={nextPath} replace />;
  }

  const ThemeIcon = preference === 'dark' ? Moon : preference === 'light' ? Sun : Monitor;

  return (
    <div className="flex min-h-screen flex-col items-center justify-center bg-slate-50 px-4 py-12 dark:bg-slate-950">
      <div className="mb-6 flex w-full max-w-md justify-end">
        <button
          type="button"
          onClick={cycleTheme}
          aria-label={`Cycle color theme (currently ${preference})`}
          className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
        >
          <ThemeIcon className="h-3.5 w-3.5" aria-hidden="true" />
          <span className="capitalize">{preference}</span>
        </button>
      </div>

      <main
        id="main-content"
        className="w-full max-w-md rounded-2xl border border-slate-200 bg-white p-8 shadow-sm dark:border-slate-800 dark:bg-slate-900"
      >
        <div className="flex items-center gap-3">
          <div className="flex h-10 w-10 items-center justify-center rounded-xl bg-indigo-600 text-white">
            <ShieldCheck className="h-5 w-5" aria-hidden="true" />
          </div>
          <div>
            <h1 className="text-xl font-bold tracking-tight text-slate-900 dark:text-white">
              Sign in to AgentForge
            </h1>
            <p className="text-xs text-slate-500 dark:text-slate-400">
              Engineering Governance &amp; Controlled Release Platform
            </p>
          </div>
        </div>

        <p className="mt-5 text-sm leading-relaxed text-slate-600 dark:text-slate-300">
          Authentication is handled via OpenID Connect (PKCE S256) and HttpOnly Backend-for-Frontend
          sessions. Tokens are never stored in browser storage.
        </p>

        {authError ? (
          <div
            role="alert"
            className="mt-4 rounded-xl border border-rose-200 bg-rose-50 p-3 text-sm text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/40 dark:text-rose-200"
          >
            Authentication failed: {authError}
          </div>
        ) : null}

        {sessionExpired && !authError ? (
          <div
            role="alert"
            className="mt-4 rounded-xl border border-amber-200 bg-amber-50 p-3 text-sm text-amber-900 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-200"
          >
            Your session has expired. Please sign in again to continue.
          </div>
        ) : null}

        <button
          type="button"
          onClick={() => beginLogin(nextPath)}
          className="mt-6 flex w-full items-center justify-center gap-2 rounded-xl bg-indigo-600 px-4 py-2.5 text-sm font-semibold text-white hover:bg-indigo-700 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-600 dark:bg-indigo-500 dark:hover:bg-indigo-400"
        >
          <Lock className="h-4 w-4" aria-hidden="true" />
          Continue with Keycloak SSO
        </button>

        <dl className="mt-6 grid grid-cols-2 gap-3 border-t border-slate-200 pt-5 text-xs dark:border-slate-800">
          <div>
            <dt className="font-medium text-slate-500 dark:text-slate-400">Session Boundary</dt>
            <dd className="mt-0.5 font-medium text-slate-800 dark:text-slate-200">
              HttpOnly + CSRF
            </dd>
          </div>
          <div>
            <dt className="font-medium text-slate-500 dark:text-slate-400">Merge Policy</dt>
            <dd className="mt-0.5 font-medium text-slate-800 dark:text-slate-200">
              Human Approval Only
            </dd>
          </div>
        </dl>
      </main>
    </div>
  );
}
