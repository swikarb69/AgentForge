import { useId, useState } from 'react';
import type { FormEvent } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Ban, KeyRound, Link2, Shield, Unlink } from 'lucide-react';
import { ConfirmDialog } from '@/components/ui/ConfirmDialog';
import { ErrorState, LoadingSkeleton } from '@/components/ui/StateViews';
import { StatusBadge } from '@/components/ui/StatusBadge';
import {
  disableUserAccount,
  fetchIdentityAudit,
  fetchUsers,
  grantUserPermission,
  linkExternalIdentity,
  unlinkExternalIdentity,
} from '@/lib/api/auth';
import { formatTimestamp } from '@/lib/format';
import {
  DisableUserSchema,
  GrantPermissionSchema,
  LinkIdentitySchema,
  UnlinkIdentitySchema,
  type RepositoryPermission,
} from '@/types/api';

export function AdminPage() {
  const queryClient = useQueryClient();

  const [grantActorId, setGrantActorId] = useState('');
  const [grantRepoId, setGrantRepoId] = useState('');
  const [grantPermission, setGrantPermission] = useState<RepositoryPermission>('read');
  const [grantError, setGrantError] = useState<string | null>(null);

  const [disableTargetId, setDisableTargetId] = useState<string | null>(null);
  const [disableReason, setDisableReason] = useState('');
  const [disableError, setDisableError] = useState<string | null>(null);

  const [linkActorId, setLinkActorId] = useState('');
  const [linkIssuer, setLinkIssuer] = useState('');
  const [linkSubject, setLinkSubject] = useState('');
  const [linkEmail, setLinkEmail] = useState('');
  const [linkEmailVerified, setLinkEmailVerified] = useState(true);
  const [linkProvider, setLinkProvider] = useState('keycloak');
  const [linkError, setLinkError] = useState<string | null>(null);

  const [unlinkIssuer, setUnlinkIssuer] = useState('');
  const [unlinkSubject, setUnlinkSubject] = useState('');
  const [unlinkReason, setUnlinkReason] = useState('');
  const [unlinkError, setUnlinkError] = useState<string | null>(null);

  const [auditFilterActor, setAuditFilterActor] = useState('');
  const [adminBanner, setAdminBanner] = useState<string | null>(null);

  const grantActorInputId = useId();
  const grantRepoInputId = useId();
  const grantPermSelectId = useId();
  const disableReasonInputId = useId();
  const auditActorFilterId = useId();

  const usersQuery = useQuery({
    queryKey: ['admin', 'users'],
    queryFn: () => fetchUsers(100, 0),
  });

  const auditQuery = useQuery({
    queryKey: ['admin', 'identity-audit', auditFilterActor],
    queryFn: () =>
      fetchIdentityAudit({
        actor_id: auditFilterActor.trim() || undefined,
        limit: 100,
      }),
  });

  const grantMutation = useMutation({
    mutationFn: (payload: {
      actorId: string;
      repository_id: string;
      permission: RepositoryPermission;
    }) =>
      grantUserPermission(payload.actorId, {
        repository_id: payload.repository_id,
        permission: payload.permission,
      }),
    onSuccess: (updated) => {
      setAdminBanner(`Granted ${grantPermission} on ${grantRepoId} to ${updated.actor_id}.`);
      setGrantRepoId('');
      void queryClient.invalidateQueries({ queryKey: ['admin', 'users'] });
      void queryClient.invalidateQueries({ queryKey: ['admin', 'identity-audit'] });
    },
  });

  const disableMutation = useMutation({
    mutationFn: (payload: { actorId: string; reason: string }) =>
      disableUserAccount(payload.actorId, { reason: payload.reason }),
    onSuccess: (updated) => {
      setAdminBanner(`Account ${updated.actor_id} disabled and sessions revoked.`);
      setDisableTargetId(null);
      setDisableReason('');
      setDisableError(null);
      void queryClient.invalidateQueries({ queryKey: ['admin', 'users'] });
      void queryClient.invalidateQueries({ queryKey: ['admin', 'identity-audit'] });
    },
  });

  const linkMutation = useMutation({
    mutationFn: linkExternalIdentity,
    onSuccess: (res) => {
      setAdminBanner(`External identity linked to ${res.actor_id}.`);
      setLinkSubject('');
      void queryClient.invalidateQueries({ queryKey: ['admin', 'users'] });
      void queryClient.invalidateQueries({ queryKey: ['admin', 'identity-audit'] });
    },
  });

  const unlinkMutation = useMutation({
    mutationFn: unlinkExternalIdentity,
    onSuccess: () => {
      setAdminBanner('External identity unlinked and sessions invalidated.');
      setUnlinkSubject('');
      setUnlinkReason('');
      void queryClient.invalidateQueries({ queryKey: ['admin', 'users'] });
      void queryClient.invalidateQueries({ queryKey: ['admin', 'identity-audit'] });
    },
  });

  function handleGrantSubmit(e: FormEvent) {
    e.preventDefault();
    const actor = grantActorId.trim();
    if (!actor) {
      setGrantError('Target actor ID is required.');
      return;
    }
    const parsed = GrantPermissionSchema.safeParse({
      repository_id: grantRepoId,
      permission: grantPermission,
    });
    if (!parsed.success) {
      setGrantError(parsed.error.issues[0]?.message ?? 'Invalid permission grant.');
      return;
    }
    setGrantError(null);
    grantMutation.mutate({
      actorId: actor,
      repository_id: parsed.data.repository_id,
      permission: parsed.data.permission,
    });
  }

  function handleLinkSubmit(e: FormEvent) {
    e.preventDefault();
    const parsed = LinkIdentitySchema.safeParse({
      target_actor_id: linkActorId,
      issuer: linkIssuer,
      subject: linkSubject,
      email: linkEmail,
      email_verified: linkEmailVerified,
      provider_name: linkProvider,
    });
    if (!parsed.success) {
      setLinkError(parsed.error.issues[0]?.message ?? 'Invalid identity link input.');
      return;
    }
    setLinkError(null);
    linkMutation.mutate(parsed.data);
  }

  function handleUnlinkSubmit(e: FormEvent) {
    e.preventDefault();
    const parsed = UnlinkIdentitySchema.safeParse({
      issuer: unlinkIssuer,
      subject: unlinkSubject,
      reason: unlinkReason,
    });
    if (!parsed.success) {
      setUnlinkError(parsed.error.issues[0]?.message ?? 'Invalid unlink request.');
      return;
    }
    setUnlinkError(null);
    unlinkMutation.mutate(parsed.data);
  }

  const users = usersQuery.data ?? [];
  const auditLogs = auditQuery.data ?? [];

  return (
    <div className="space-y-6">
      <div>
        <h1 className="flex items-center gap-2 text-2xl font-bold tracking-tight text-slate-900 dark:text-white">
          <Shield className="h-6 w-6 text-indigo-600 dark:text-indigo-400" aria-hidden="true" />
          Identity &amp; ACL Administration
        </h1>
        <p className="mt-1 text-sm text-slate-600 dark:text-slate-400">
          Manage repository-scoped permissions, account status, explicit (issuer, subject) identity
          links, and security audit logs.
        </p>
      </div>

      {adminBanner ? (
        <div
          role="status"
          aria-live="polite"
          className="rounded-xl border border-emerald-200 bg-emerald-50 p-3 text-sm text-emerald-900 dark:border-emerald-800 dark:bg-emerald-950/40 dark:text-emerald-200"
        >
          {adminBanner}
        </div>
      ) : null}

      <section className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
        <h2
          id="users-directory-heading"
          className="mb-3 text-base font-semibold text-slate-900 dark:text-white"
        >
          Registered Accounts ({users.length})
        </h2>

        {usersQuery.isPending ? (
          <LoadingSkeleton lines={5} label="Loading registered users" />
        ) : usersQuery.isError ? (
          <ErrorState error={usersQuery.error} onRetry={() => void usersQuery.refetch()} />
        ) : (
          <div
            className="table-scroll-region"
            role="region"
            aria-labelledby="users-directory-heading"
            tabIndex={0}
          >
            <table className="w-full min-w-[46rem] text-left text-xs">
              <thead className="border-b border-slate-200 uppercase text-slate-500 dark:border-slate-800 dark:text-slate-400">
                <tr>
                  <th scope="col" className="py-2 pr-3 font-semibold">
                    Actor / Username
                  </th>
                  <th scope="col" className="px-3 py-2 font-semibold">
                    Roles
                  </th>
                  <th scope="col" className="px-3 py-2 font-semibold">
                    Repository ACLs
                  </th>
                  <th scope="col" className="px-3 py-2 font-semibold">
                    Status
                  </th>
                  <th scope="col" className="pl-3 py-2 font-semibold">
                    Actions
                  </th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                {users.map((user) => (
                  <tr key={user.actor_id}>
                    <td className="py-3 pr-3">
                      <div className="font-mono font-semibold text-slate-900 dark:text-white">
                        {user.actor_id}
                      </div>
                      <div className="text-slate-500 dark:text-slate-400">
                        {user.username} • {user.display_name}
                      </div>
                    </td>
                    <td className="px-3 py-3">
                      <div className="flex flex-wrap gap-1">
                        {user.roles.map((r) => (
                          <StatusBadge key={r} status={r} tone="info" />
                        ))}
                      </div>
                    </td>
                    <td className="px-3 py-3 font-mono text-slate-700 dark:text-slate-300">
                      {Object.keys(user.repository_permissions).length === 0
                        ? 'None'
                        : Object.entries(user.repository_permissions)
                            .map(([repo, perms]) => `${repo}:[${perms.join(',')}]`)
                            .join(' ')}
                    </td>
                    <td className="px-3 py-3">
                      <StatusBadge
                        status={user.is_disabled ? 'disabled' : 'active'}
                        tone={user.is_disabled ? 'danger' : 'success'}
                      />
                    </td>
                    <td className="pl-3 py-3">
                      <div className="flex flex-wrap gap-1.5">
                        <button
                          type="button"
                          onClick={() => setGrantActorId(user.actor_id)}
                          className="rounded border border-slate-300 px-2 py-1 font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800"
                        >
                          Select for ACL
                        </button>
                        {!user.is_disabled ? (
                          <button
                            type="button"
                            onClick={() => setDisableTargetId(user.actor_id)}
                            className="inline-flex items-center gap-1 rounded border border-rose-300 px-2 py-1 font-medium text-rose-700 hover:bg-rose-50 dark:border-rose-800 dark:text-rose-300"
                          >
                            <Ban className="h-3 w-3" aria-hidden="true" />
                            Disable
                          </button>
                        ) : null}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <div className="grid gap-6 lg:grid-cols-3">
        <section className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
          <h2 className="flex items-center gap-2 text-base font-semibold text-slate-900 dark:text-white">
            <KeyRound className="h-4 w-4 text-indigo-600 dark:text-indigo-400" aria-hidden="true" />
            Grant Repository ACL
          </h2>
          <form onSubmit={handleGrantSubmit} noValidate className="mt-4 space-y-3">
            <div>
              <label
                htmlFor={grantActorInputId}
                className="block text-xs font-medium text-slate-700 dark:text-slate-300"
              >
                Target Actor ID
              </label>
              <input
                id={grantActorInputId}
                type="text"
                value={grantActorId}
                onChange={(e) => {
                  setGrantActorId(e.target.value);
                  setGrantError(null);
                }}
                placeholder="e.g. usr-alice"
                className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-1.5 font-mono text-xs text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
              />
            </div>

            <div>
              <label
                htmlFor={grantRepoInputId}
                className="block text-xs font-medium text-slate-700 dark:text-slate-300"
              >
                Repository ID
              </label>
              <input
                id={grantRepoInputId}
                type="text"
                value={grantRepoId}
                onChange={(e) => {
                  setGrantRepoId(e.target.value);
                  setGrantError(null);
                }}
                placeholder="e.g. org/repo"
                className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-1.5 font-mono text-xs text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
              />
            </div>

            <div>
              <label
                htmlFor={grantPermSelectId}
                className="block text-xs font-medium text-slate-700 dark:text-slate-300"
              >
                Permission
              </label>
              <select
                id={grantPermSelectId}
                value={grantPermission}
                onChange={(e) => setGrantPermission(e.target.value as RepositoryPermission)}
                className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
              >
                <option value="read">read</option>
                <option value="triage">triage</option>
                <option value="write">write</option>
                <option value="approve">approve</option>
                <option value="release">release</option>
                <option value="admin">admin</option>
              </select>
            </div>

            {grantError ? <p className="text-xs text-rose-600">{grantError}</p> : null}
            {grantMutation.isError ? <ErrorState error={grantMutation.error} /> : null}

            <button
              type="submit"
              disabled={grantMutation.isPending}
              className="rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
            >
              {grantMutation.isPending ? 'Granting…' : 'Grant Permission'}
            </button>
          </form>
        </section>

        <section className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
          <h2 className="flex items-center gap-2 text-base font-semibold text-slate-900 dark:text-white">
            <Link2 className="h-4 w-4 text-indigo-600 dark:text-indigo-400" aria-hidden="true" />
            Link OIDC External Identity
          </h2>
          <form onSubmit={handleLinkSubmit} noValidate className="mt-4 space-y-2.5 text-xs">
            <input
              type="text"
              aria-label="External Link Target Actor ID"
              placeholder="Target Actor ID"
              value={linkActorId}
              onChange={(e) => setLinkActorId(e.target.value)}
              className="w-full rounded-lg border border-slate-300 bg-white px-3 py-1.5 font-mono text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
            />
            <input
              type="text"
              aria-label="OIDC Issuer"
              placeholder="Issuer URL"
              value={linkIssuer}
              onChange={(e) => setLinkIssuer(e.target.value)}
              className="w-full rounded-lg border border-slate-300 bg-white px-3 py-1.5 font-mono text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
            />
            <input
              type="text"
              aria-label="External Subject"
              placeholder="Subject (sub)"
              value={linkSubject}
              onChange={(e) => setLinkSubject(e.target.value)}
              className="w-full rounded-lg border border-slate-300 bg-white px-3 py-1.5 font-mono text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
            />
            <input
              type="email"
              aria-label="Email (optional)"
              placeholder="Verified email (optional)"
              value={linkEmail}
              onChange={(e) => setLinkEmail(e.target.value)}
              className="w-full rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
            />
            <div className="flex items-center justify-between gap-2">
              <label className="inline-flex items-center gap-1.5 text-slate-700 dark:text-slate-300">
                <input
                  type="checkbox"
                  checked={linkEmailVerified}
                  onChange={(e) => setLinkEmailVerified(e.target.checked)}
                />
                Email verified
              </label>
              <input
                type="text"
                aria-label="Provider Name"
                value={linkProvider}
                onChange={(e) => setLinkProvider(e.target.value)}
                className="w-28 rounded border border-slate-300 bg-white px-2 py-1 text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
              />
            </div>

            {linkError ? <p className="text-rose-600">{linkError}</p> : null}
            {linkMutation.isError ? <ErrorState error={linkMutation.error} /> : null}

            <button
              type="submit"
              disabled={linkMutation.isPending}
              className="rounded-lg bg-indigo-600 px-3.5 py-2 font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
            >
              {linkMutation.isPending ? 'Linking…' : 'Link Identity'}
            </button>
          </form>
        </section>

        <section className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
          <h2 className="flex items-center gap-2 text-base font-semibold text-slate-900 dark:text-white">
            <Unlink className="h-4 w-4 text-rose-600 dark:text-rose-400" aria-hidden="true" />
            Unlink OIDC External Identity
          </h2>
          <form onSubmit={handleUnlinkSubmit} noValidate className="mt-4 space-y-2.5 text-xs">
            <input
              type="text"
              aria-label="Unlink Issuer"
              placeholder="Issuer URL"
              value={unlinkIssuer}
              onChange={(e) => setUnlinkIssuer(e.target.value)}
              className="w-full rounded-lg border border-slate-300 bg-white px-3 py-1.5 font-mono text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
            />
            <input
              type="text"
              aria-label="Unlink Subject"
              placeholder="Subject (sub)"
              value={unlinkSubject}
              onChange={(e) => setUnlinkSubject(e.target.value)}
              className="w-full rounded-lg border border-slate-300 bg-white px-3 py-1.5 font-mono text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
            />
            <input
              type="text"
              aria-label="Unlink Audit Reason"
              placeholder="Audit reason"
              value={unlinkReason}
              onChange={(e) => setUnlinkReason(e.target.value)}
              className="w-full rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
            />

            {unlinkError ? <p className="text-rose-600">{unlinkError}</p> : null}
            {unlinkMutation.isError ? <ErrorState error={unlinkMutation.error} /> : null}

            <button
              type="submit"
              disabled={unlinkMutation.isPending}
              className="rounded-lg bg-rose-600 px-3.5 py-2 font-semibold text-white hover:bg-rose-700 disabled:opacity-50"
            >
              {unlinkMutation.isPending ? 'Unlinking…' : 'Unlink Identity'}
            </button>
          </form>
        </section>
      </div>

      <section className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
          <h2
            id="identity-audit-heading"
            className="text-base font-semibold text-slate-900 dark:text-white"
          >
            Identity Security Audit Stream ({auditLogs.length})
          </h2>
          <div>
            <label htmlFor={auditActorFilterId} className="visually-hidden">
              Filter audit stream by Actor ID
            </label>
            <input
              id={auditActorFilterId}
              type="search"
              value={auditFilterActor}
              onChange={(e) => setAuditFilterActor(e.target.value)}
              placeholder="Filter by actor ID…"
              className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
            />
          </div>
        </div>

        {auditQuery.isPending ? (
          <LoadingSkeleton lines={4} label="Loading identity audit events" />
        ) : auditQuery.isError ? (
          <ErrorState error={auditQuery.error} />
        ) : (
          <div
            className="table-scroll-region"
            role="region"
            aria-labelledby="identity-audit-heading"
            tabIndex={0}
          >
            <table className="w-full min-w-[44rem] text-left text-xs">
              <thead className="border-b border-slate-200 uppercase text-slate-500 dark:border-slate-800 dark:text-slate-400">
                <tr>
                  <th scope="col" className="py-2 pr-3 font-semibold">
                    Event
                  </th>
                  <th scope="col" className="px-3 py-2 font-semibold">
                    Actor
                  </th>
                  <th scope="col" className="px-3 py-2 font-semibold">
                    Outcome
                  </th>
                  <th scope="col" className="px-3 py-2 font-semibold">
                    Reason
                  </th>
                  <th scope="col" className="pl-3 py-2 font-semibold">
                    Timestamp
                  </th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                {auditLogs.map((ev) => (
                  <tr key={ev.event_id}>
                    <td className="py-2 pr-3 font-mono font-semibold text-slate-900 dark:text-white">
                      {ev.event_type}
                    </td>
                    <td className="px-3 py-2 font-mono text-slate-700 dark:text-slate-300">
                      {ev.actor_id}
                    </td>
                    <td className="px-3 py-2">
                      <StatusBadge
                        status={ev.outcome}
                        tone={
                          ev.outcome === 'allowed' || ev.outcome === 'success'
                            ? 'success'
                            : 'warning'
                        }
                      />
                    </td>
                    <td className="px-3 py-2 text-slate-600 dark:text-slate-300">
                      {ev.reason ?? '—'}
                    </td>
                    <td className="pl-3 py-2 text-slate-500 dark:text-slate-400">
                      {formatTimestamp(ev.created_at)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <ConfirmDialog
        open={Boolean(disableTargetId)}
        title="Disable User Account"
        description={`Disable account ${disableTargetId ?? ''} and immediately revoke all active BFF sessions?`}
        confirmLabel="Disable Account"
        destructive
        isSubmitting={disableMutation.isPending}
        onConfirm={() => {
          const parsed = DisableUserSchema.safeParse({ reason: disableReason });
          if (!parsed.success) {
            setDisableError(parsed.error.issues[0]?.message ?? 'Reason required.');
            return;
          }
          if (disableTargetId) {
            disableMutation.mutate({ actorId: disableTargetId, reason: parsed.data.reason });
          }
        }}
        onCancel={() => {
          setDisableTargetId(null);
          setDisableError(null);
        }}
      >
        <label
          htmlFor={disableReasonInputId}
          className="block text-xs font-medium text-slate-700 dark:text-slate-300"
        >
          Disable Reason *
        </label>
        <input
          id={disableReasonInputId}
          type="text"
          value={disableReason}
          onChange={(e) => {
            setDisableReason(e.target.value);
            if (disableError) setDisableError(null);
          }}
          placeholder="e.g. Offboarded contributor"
          className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
        />
        {disableError ? <p className="mt-1 text-xs text-rose-600">{disableError}</p> : null}
      </ConfirmDialog>
    </div>
  );
}
