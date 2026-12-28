import { useQuery } from '@tanstack/react-query';
import { LogOut, Monitor, Moon, Sun, UserCheck } from 'lucide-react';
import { ErrorState, LoadingSkeleton } from '@/components/ui/StateViews';
import { StatusBadge } from '@/components/ui/StatusBadge';
import { fetchCurrentUser } from '@/lib/api/auth';
import { useAuth } from '@/lib/auth/AuthContext';
import { useTheme } from '@/lib/theme/ThemeProvider';
import type { ThemePreference } from '@/types/api';

const THEME_OPTIONS: Array<{
  value: ThemePreference;
  label: string;
  description: string;
  icon: typeof Sun;
}> = [
  {
    value: 'light',
    label: 'Light',
    description: 'High-contrast daylight workspace palette',
    icon: Sun,
  },
  {
    value: 'dark',
    label: 'Dark',
    description: 'Low-glare slate surface for long reviews',
    icon: Moon,
  },
  {
    value: 'system',
    label: 'System',
    description: 'Follow OS prefers-color-scheme automatically',
    icon: Monitor,
  },
];

export function SettingsProfilePage() {
  const { session, logout } = useAuth();
  const { preference, setPreference } = useTheme();

  const meQuery = useQuery({
    queryKey: ['auth', 'me'],
    queryFn: fetchCurrentUser,
    initialData: session ?? undefined,
  });

  const user = meQuery.data;
  const permissionEntries = Object.entries(user?.repository_permissions ?? {});

  return (
    <div className="mx-auto max-w-4xl space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-slate-900 dark:text-white">
            Profile &amp; Settings
          </h1>
          <p className="mt-1 text-sm text-slate-600 dark:text-slate-400">
            Authenticated BFF identity details, explicit repository permissions, and display
            preferences.
          </p>
        </div>

        <button
          type="button"
          onClick={() => void logout()}
          className="inline-flex items-center gap-1.5 rounded-lg border border-rose-300 bg-white px-3.5 py-2 text-xs font-semibold text-rose-700 hover:bg-rose-50 dark:border-rose-800 dark:bg-slate-900 dark:text-rose-300 dark:hover:bg-rose-950/40"
        >
          <LogOut className="h-4 w-4" aria-hidden="true" />
          Sign Out of Session
        </button>
      </div>

      {meQuery.isPending ? (
        <LoadingSkeleton lines={4} label="Loading profile" />
      ) : meQuery.isError ? (
        <ErrorState error={meQuery.error} onRetry={() => void meQuery.refetch()} />
      ) : user ? (
        <section className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
          <div className="flex items-center gap-2">
            <UserCheck
              className="h-5 w-5 text-indigo-600 dark:text-indigo-400"
              aria-hidden="true"
            />
            <h2 className="text-base font-semibold text-slate-900 dark:text-white">
              Authenticated Actor Identity
            </h2>
          </div>

          <dl className="mt-4 grid gap-4 text-xs sm:grid-cols-2 lg:grid-cols-3">
            <div>
              <dt className="text-slate-500 dark:text-slate-400">Actor ID</dt>
              <dd className="mt-1 font-mono font-semibold text-slate-900 dark:text-white">
                {user.actor_id}
              </dd>
            </div>
            <div>
              <dt className="text-slate-500 dark:text-slate-400">Username</dt>
              <dd className="mt-1 font-mono text-slate-900 dark:text-white">{user.username}</dd>
            </div>
            <div>
              <dt className="text-slate-500 dark:text-slate-400">Display Name</dt>
              <dd className="mt-1 text-slate-900 dark:text-white">{user.display_name}</dd>
            </div>
            <div>
              <dt className="text-slate-500 dark:text-slate-400">Email</dt>
              <dd className="mt-1 text-slate-900 dark:text-white">{user.email ?? '—'}</dd>
            </div>
            <div>
              <dt className="text-slate-500 dark:text-slate-400">Auth Provider</dt>
              <dd className="mt-1 font-mono text-slate-900 dark:text-white">
                {user.auth_provider}
              </dd>
            </div>
            <div>
              <dt className="text-slate-500 dark:text-slate-400">Platform Roles</dt>
              <dd className="mt-1 flex flex-wrap gap-1">
                {user.roles.map((role) => (
                  <StatusBadge key={role} status={role} tone="info" />
                ))}
              </dd>
            </div>
          </dl>

          <h3
            id="acl-matrix-heading"
            className="mt-6 text-sm font-semibold text-slate-900 dark:text-white"
          >
            Repository Access Control List ({permissionEntries.length})
          </h3>
          {permissionEntries.length === 0 ? (
            <p className="mt-2 text-xs text-slate-500 dark:text-slate-400">
              No explicit repository grants assigned.
            </p>
          ) : (
            <div
              className="table-scroll-region mt-3"
              role="region"
              aria-labelledby="acl-matrix-heading"
              tabIndex={0}
            >
              <table className="w-full min-w-[26rem] text-left text-xs">
                <thead className="border-b border-slate-200 uppercase text-slate-500 dark:border-slate-800 dark:text-slate-400">
                  <tr>
                    <th scope="col" className="py-2 pr-4 font-semibold">
                      Repository
                    </th>
                    <th scope="col" className="pl-3 py-2 font-semibold">
                      Permissions
                    </th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                  {permissionEntries.map(([repoId, perms]) => (
                    <tr key={repoId}>
                      <td className="py-2 pr-4 font-mono font-semibold text-slate-900 dark:text-white">
                        {repoId}
                      </td>
                      <td className="pl-3 py-2">
                        <div className="flex flex-wrap gap-1">
                          {perms.map((p) => (
                            <StatusBadge key={p} status={p} tone="info" />
                          ))}
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      ) : null}

      <section className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
        <fieldset>
          <legend className="text-base font-semibold text-slate-900 dark:text-white">
            Appearance &amp; Theme
          </legend>
          <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
            Persists across tabs using color-scheme metadata with zero flash on reload.
          </p>

          <div className="mt-4 grid gap-3 sm:grid-cols-3">
            {THEME_OPTIONS.map((option) => {
              const Icon = option.icon;
              const checked = preference === option.value;
              return (
                <label
                  key={option.value}
                  className={`flex cursor-pointer items-start gap-3 rounded-xl border p-3.5 transition-colors ${
                    checked
                      ? 'border-indigo-600 bg-indigo-50/70 dark:border-indigo-400 dark:bg-indigo-950/50'
                      : 'border-slate-200 hover:bg-slate-50 dark:border-slate-800 dark:hover:bg-slate-800/60'
                  }`}
                >
                  <input
                    type="radio"
                    name="theme-preference"
                    value={option.value}
                    checked={checked}
                    onChange={() => setPreference(option.value)}
                    className="mt-0.5 h-4 w-4 text-indigo-600"
                  />
                  <div>
                    <div className="flex items-center gap-1.5 text-sm font-semibold text-slate-900 dark:text-white">
                      <Icon
                        className="h-4 w-4 text-indigo-600 dark:text-indigo-400"
                        aria-hidden="true"
                      />
                      {option.label}
                    </div>
                    <p className="mt-0.5 text-xs text-slate-500 dark:text-slate-400">
                      {option.description}
                    </p>
                  </div>
                </label>
              );
            })}
          </div>
        </fieldset>
      </section>
    </div>
  );
}
