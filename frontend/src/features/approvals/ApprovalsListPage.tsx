import { useId, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link, useSearchParams } from 'react-router-dom';
import { ExternalLink, Plus, ShieldCheck } from 'lucide-react';
import { EmptyState, ErrorState, LoadingSkeleton } from '@/components/ui/StateViews';
import { StatusBadge } from '@/components/ui/StatusBadge';
import { fetchApprovalRequests, fetchReleases } from '@/lib/api/approvals';
import { fetchAuthorizedRepositories } from '@/lib/api/repositories';
import { formatTimestamp, truncateDigest } from '@/lib/format';

export function ApprovalsListPage() {
  const [searchParams] = useSearchParams();
  const [repoFilter, setRepoFilter] = useState(searchParams.get('repository_id') ?? '');
  const [statusFilter, setStatusFilter] = useState('');

  const repoFilterId = useId();
  const statusFilterId = useId();

  const reposQuery = useQuery({
    queryKey: ['repositories', 'directory'],
    queryFn: () => fetchAuthorizedRepositories(),
  });

  const approvalsQuery = useQuery({
    queryKey: ['approvals', 'list', repoFilter, statusFilter],
    queryFn: () =>
      fetchApprovalRequests({
        repository_id: repoFilter || undefined,
        status: statusFilter || undefined,
      }),
  });

  const releasesQuery = useQuery({
    queryKey: ['approvals', 'releases', repoFilter],
    queryFn: () => fetchReleases(repoFilter || undefined),
  });

  const requests = approvalsQuery.data ?? [];
  const releases = releasesQuery.data ?? [];
  const repos = reposQuery.data?.repositories ?? [];

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-slate-900 dark:text-white">
            Approvals &amp; Releases
          </h1>
          <p className="mt-1 text-sm text-slate-600 dark:text-slate-400">
            Cryptographically bound patch review queue, 13-point readiness verification, and
            controlled PR releases.
          </p>
        </div>

        <Link
          to="/approvals/new"
          className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-sm font-semibold text-white hover:bg-indigo-700"
        >
          <Plus className="h-4 w-4" aria-hidden="true" />
          New Approval Request
        </Link>
      </div>

      <div className="flex flex-wrap items-end gap-3 rounded-xl border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-900">
        <div>
          <label
            htmlFor={repoFilterId}
            className="block text-xs font-medium text-slate-600 dark:text-slate-400"
          >
            Repository
          </label>
          <select
            id={repoFilterId}
            value={repoFilter}
            onChange={(e) => setRepoFilter(e.target.value)}
            className="mt-1 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
          >
            <option value="">All authorized repositories</option>
            {repos.map((r) => (
              <option key={r.repository_id} value={r.repository_id}>
                {r.repository_id}
              </option>
            ))}
          </select>
        </div>

        <div>
          <label
            htmlFor={statusFilterId}
            className="block text-xs font-medium text-slate-600 dark:text-slate-400"
          >
            Approval Status
          </label>
          <select
            id={statusFilterId}
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value)}
            className="mt-1 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
          >
            <option value="">All statuses</option>
            <option value="pending">Pending</option>
            <option value="approved">Approved</option>
            <option value="changes_requested">Changes Requested</option>
            <option value="rejected">Rejected</option>
            <option value="revoked">Revoked</option>
            <option value="blocked">Blocked</option>
          </select>
        </div>
      </div>

      {approvalsQuery.isPending ? (
        <LoadingSkeleton lines={5} label="Loading approval requests" />
      ) : approvalsQuery.isError ? (
        <ErrorState
          title="Could not load approval requests"
          error={approvalsQuery.error}
          onRetry={() => void approvalsQuery.refetch()}
        />
      ) : requests.length === 0 ? (
        <EmptyState
          title="No approval requests"
          description="Create an approval request from a verified generation artifact or clear active filters."
          action={
            <Link
              to="/approvals/new"
              className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white hover:bg-indigo-700"
            >
              <ShieldCheck className="h-4 w-4" aria-hidden="true" />
              Create Approval Request
            </Link>
          }
        />
      ) : (
        <section className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
          <h2
            id="approvals-queue-heading"
            className="mb-3 text-base font-semibold text-slate-900 dark:text-white"
          >
            Approval Requests ({requests.length})
          </h2>
          <div
            className="table-scroll-region"
            role="region"
            aria-labelledby="approvals-queue-heading"
            tabIndex={0}
          >
            <table className="w-full min-w-[48rem] text-left text-sm">
              <thead className="border-b border-slate-200 text-xs uppercase text-slate-500 dark:border-slate-800 dark:text-slate-400">
                <tr>
                  <th scope="col" className="py-2.5 pr-3 font-semibold">
                    Candidate / ID
                  </th>
                  <th scope="col" className="px-3 py-2.5 font-semibold">
                    Repository
                  </th>
                  <th scope="col" className="px-3 py-2.5 font-semibold">
                    Patch SHA-256
                  </th>
                  <th scope="col" className="px-3 py-2.5 font-semibold">
                    Risk
                  </th>
                  <th scope="col" className="px-3 py-2.5 font-semibold">
                    Status
                  </th>
                  <th scope="col" className="pl-3 py-2.5 font-semibold">
                    Created
                  </th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                {requests.map((req) => (
                  <tr key={req.approval_id}>
                    <td className="py-3 pr-3">
                      <Link
                        to={`/approvals/${encodeURIComponent(req.approval_id)}`}
                        className="font-mono text-xs font-semibold text-indigo-600 hover:underline dark:text-indigo-400"
                      >
                        {req.release_candidate_id}
                      </Link>
                      <div className="font-mono text-[11px] text-slate-500 dark:text-slate-400">
                        {req.approval_id}
                      </div>
                    </td>
                    <td className="px-3 py-3 font-mono text-xs text-slate-800 dark:text-slate-200">
                      {req.repository_id}
                    </td>
                    <td className="px-3 py-3 font-mono text-xs text-slate-600 dark:text-slate-300">
                      {truncateDigest(req.artifact_binding.patch_hash)}
                    </td>
                    <td className="px-3 py-3">
                      <StatusBadge status={req.risk_level} />
                    </td>
                    <td className="px-3 py-3">
                      <StatusBadge status={req.status} />
                    </td>
                    <td className="pl-3 py-3 text-xs text-slate-500 dark:text-slate-400">
                      {formatTimestamp(req.created_at)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}

      <section className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <h2
            id="releases-history-heading"
            className="text-base font-semibold text-slate-900 dark:text-white"
          >
            Release Execution History
          </h2>
          <span className="rounded-full border border-emerald-200 bg-emerald-50 px-2.5 py-0.5 text-xs font-medium text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/50 dark:text-emerald-300">
            Auto-merge disabled
          </span>
        </div>

        {releasesQuery.isPending ? (
          <LoadingSkeleton lines={3} label="Loading release history" />
        ) : releasesQuery.isError ? (
          <ErrorState error={releasesQuery.error} />
        ) : releases.length === 0 ? (
          <p className="text-sm text-slate-500 dark:text-slate-400">
            No dry-run or controlled PR releases executed yet.
          </p>
        ) : (
          <div
            className="table-scroll-region"
            role="region"
            aria-labelledby="releases-history-heading"
            tabIndex={0}
          >
            <table className="w-full min-w-[44rem] text-left text-sm">
              <thead className="border-b border-slate-200 text-xs uppercase text-slate-500 dark:border-slate-800 dark:text-slate-400">
                <tr>
                  <th scope="col" className="py-2 pr-3 font-semibold">
                    Release ID
                  </th>
                  <th scope="col" className="px-3 py-2 font-semibold">
                    Repository
                  </th>
                  <th scope="col" className="px-3 py-2 font-semibold">
                    Mode
                  </th>
                  <th scope="col" className="px-3 py-2 font-semibold">
                    Branch / PR
                  </th>
                  <th scope="col" className="pl-3 py-2 font-semibold">
                    Status
                  </th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                {releases.map((rel) => (
                  <tr key={rel.release_id}>
                    <td className="py-2.5 pr-3 font-mono text-xs font-semibold text-slate-900 dark:text-white">
                      <Link
                        to={`/approvals/${encodeURIComponent(rel.approval_id)}`}
                        className="text-indigo-600 hover:underline dark:text-indigo-400"
                      >
                        {rel.release_id}
                      </Link>
                    </td>
                    <td className="px-3 py-2.5 font-mono text-xs text-slate-700 dark:text-slate-300">
                      {rel.repository_id}
                    </td>
                    <td className="px-3 py-2.5">
                      <StatusBadge
                        status={rel.dry_run ? 'dry_run' : 'live_pr'}
                        tone={rel.dry_run ? 'info' : 'warning'}
                      />
                    </td>
                    <td className="px-3 py-2.5 text-xs">
                      <div className="font-mono text-slate-700 dark:text-slate-300">
                        {rel.release_branch || '—'}
                      </div>
                      {rel.pull_request?.pr_url && /^https?:\/\//i.test(rel.pull_request.pr_url) ? (
                        <a
                          href={rel.pull_request.pr_url}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="inline-flex items-center gap-1 text-indigo-600 hover:underline dark:text-indigo-400"
                        >
                          PR #{rel.pull_request.pr_number}{' '}
                          <ExternalLink className="h-3 w-3" aria-hidden="true" />
                        </a>
                      ) : null}
                    </td>
                    <td className="pl-3 py-2.5">
                      <StatusBadge status={rel.status} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}
