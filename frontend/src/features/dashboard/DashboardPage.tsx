import { useQuery } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
import { Activity, ArrowRight, FolderGit2, PlaySquare, ShieldCheck } from 'lucide-react';
import { EmptyState, ErrorState, LoadingSkeleton } from '@/components/ui/StateViews';
import { StatusBadge } from '@/components/ui/StatusBadge';
import { fetchDashboardSummary } from '@/lib/api/dashboard';
import { fetchHealth, fetchReadiness } from '@/lib/api/system';
import { formatTimestamp } from '@/lib/format';

export function DashboardPage() {
  const summaryQuery = useQuery({
    queryKey: ['dashboard', 'summary'],
    queryFn: fetchDashboardSummary,
  });

  const healthQuery = useQuery({
    queryKey: ['system', 'health'],
    queryFn: fetchHealth,
    retry: false,
  });

  const readyQuery = useQuery({
    queryKey: ['system', 'ready'],
    queryFn: fetchReadiness,
    retry: false,
  });

  const data = summaryQuery.data;

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-slate-900 dark:text-white">
            Engineering Dashboard
          </h1>
          <p className="mt-1 text-sm text-slate-600 dark:text-slate-400">
            Authorized repositories, active governance workflows, pending human approvals, and
            verified executions.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <div className="inline-flex items-center gap-2 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs dark:border-slate-800 dark:bg-slate-900">
            <span className="font-medium text-slate-500 dark:text-slate-400">API Health:</span>
            {healthQuery.isPending ? (
              <span className="text-slate-500">Checking…</span>
            ) : healthQuery.isError ? (
              <StatusBadge status="unavailable" tone="danger" />
            ) : (
              <StatusBadge status={String(healthQuery.data?.status ?? 'ok')} tone="success" />
            )}
          </div>
          <div className="inline-flex items-center gap-2 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs dark:border-slate-800 dark:bg-slate-900">
            <span className="font-medium text-slate-500 dark:text-slate-400">Readiness:</span>
            {readyQuery.isPending ? (
              <span className="text-slate-500">Checking…</span>
            ) : readyQuery.isError ? (
              <StatusBadge status="not_ready" tone="warning" />
            ) : (
              <StatusBadge status={String(readyQuery.data?.status ?? 'ready')} tone="success" />
            )}
          </div>
        </div>
      </div>

      <div className="flex flex-wrap gap-3">
        <Link
          to="/workflows"
          className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-sm font-semibold text-white hover:bg-indigo-700"
        >
          <Activity className="h-4 w-4" aria-hidden="true" />
          Manage Workflows
        </Link>
        <Link
          to="/approvals/new"
          className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-sm font-medium text-slate-800 hover:bg-slate-50 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
        >
          <ShieldCheck className="h-4 w-4" aria-hidden="true" />
          New Approval Request
        </Link>
        <Link
          to="/repositories"
          className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-sm font-medium text-slate-800 hover:bg-slate-50 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
        >
          <FolderGit2 className="h-4 w-4" aria-hidden="true" />
          Browse Repositories
        </Link>
      </div>

      {summaryQuery.isPending ? (
        <LoadingSkeleton lines={6} label="Loading dashboard summary" />
      ) : summaryQuery.isError ? (
        <ErrorState
          title="Could not load dashboard summary"
          error={summaryQuery.error}
          onRetry={() => void summaryQuery.refetch()}
        />
      ) : data ? (
        <>
          <section aria-label="Key metrics" className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
            <div className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
              <div className="flex items-center justify-between text-xs font-medium text-slate-500 dark:text-slate-400">
                <span>Authorized Repositories</span>
                <FolderGit2
                  className="h-4 w-4 text-indigo-600 dark:text-indigo-400"
                  aria-hidden="true"
                />
              </div>
              <div className="mt-2 text-3xl font-bold text-slate-900 dark:text-white">
                {data.authorized_repositories_count}
              </div>
              <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
                Scoped by repository ACL grants
              </p>
            </div>

            <div className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
              <div className="flex items-center justify-between text-xs font-medium text-slate-500 dark:text-slate-400">
                <span>Active Workflows</span>
                <Activity
                  className="h-4 w-4 text-indigo-600 dark:text-indigo-400"
                  aria-hidden="true"
                />
              </div>
              <div className="mt-2 text-3xl font-bold text-slate-900 dark:text-white">
                {data.workflow_counts.active}
              </div>
              <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
                {data.workflow_counts.total} total • {data.workflow_counts.waiting_for_approval}{' '}
                waiting approval
              </p>
            </div>

            <div className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
              <div className="flex items-center justify-between text-xs font-medium text-slate-500 dark:text-slate-400">
                <span>Pending Approvals</span>
                <ShieldCheck
                  className="h-4 w-4 text-amber-600 dark:text-amber-400"
                  aria-hidden="true"
                />
              </div>
              <div className="mt-2 text-3xl font-bold text-slate-900 dark:text-white">
                {data.approval_counts.pending}
              </div>
              <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
                {data.approval_counts.approved} approved • {data.approval_counts.blocked} blocked
              </p>
            </div>

            <div className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
              <div className="flex items-center justify-between text-xs font-medium text-slate-500 dark:text-slate-400">
                <span>Recent Executions</span>
                <PlaySquare
                  className="h-4 w-4 text-emerald-600 dark:text-emerald-400"
                  aria-hidden="true"
                />
              </div>
              <div className="mt-2 text-3xl font-bold text-slate-900 dark:text-white">
                {data.recent_executions.length}
              </div>
              <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
                Sandboxed verification summaries
              </p>
            </div>
          </section>

          <div className="grid gap-6 lg:grid-cols-2">
            <section className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
              <div className="flex items-center justify-between">
                <h2
                  id="pending-approvals-heading"
                  className="text-base font-semibold text-slate-900 dark:text-white"
                >
                  Pending Approvals Queue
                </h2>
                <Link
                  to="/approvals"
                  className="inline-flex items-center gap-1 text-xs font-medium text-indigo-600 hover:underline dark:text-indigo-400"
                >
                  View all <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
                </Link>
              </div>

              {data.pending_approvals.length === 0 ? (
                <div className="mt-4">
                  <EmptyState
                    title="No pending approvals"
                    description="No release candidates currently await human review in your authorized repositories."
                  />
                </div>
              ) : (
                <div
                  className="table-scroll-region mt-4"
                  role="region"
                  aria-labelledby="pending-approvals-heading"
                  tabIndex={0}
                >
                  <table className="w-full min-w-[30rem] text-left text-sm">
                    <thead className="border-b border-slate-200 text-xs uppercase text-slate-500 dark:border-slate-800 dark:text-slate-400">
                      <tr>
                        <th scope="col" className="py-2 pr-3 font-semibold">
                          Candidate
                        </th>
                        <th scope="col" className="px-3 py-2 font-semibold">
                          Repository
                        </th>
                        <th scope="col" className="px-3 py-2 font-semibold">
                          Risk
                        </th>
                        <th scope="col" className="pl-3 py-2 font-semibold">
                          Requested
                        </th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                      {data.pending_approvals.map((item) => (
                        <tr key={item.approval_id}>
                          <td className="py-2.5 pr-3">
                            <Link
                              to={`/approvals/${encodeURIComponent(item.approval_id)}`}
                              className="font-mono text-xs font-semibold text-indigo-600 hover:underline dark:text-indigo-400"
                            >
                              {item.release_candidate_id}
                            </Link>
                          </td>
                          <td className="px-3 py-2.5 font-mono text-xs text-slate-700 dark:text-slate-300">
                            {item.repository_id}
                          </td>
                          <td className="px-3 py-2.5">
                            <StatusBadge status={item.risk_level} />
                          </td>
                          <td className="pl-3 py-2.5 text-xs text-slate-500 dark:text-slate-400">
                            {formatTimestamp(item.created_at)}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </section>

            <section className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
              <div className="flex items-center justify-between">
                <h2
                  id="recent-workflows-heading"
                  className="text-base font-semibold text-slate-900 dark:text-white"
                >
                  Recent Workflows
                </h2>
                <Link
                  to="/workflows"
                  className="inline-flex items-center gap-1 text-xs font-medium text-indigo-600 hover:underline dark:text-indigo-400"
                >
                  View all <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
                </Link>
              </div>

              {data.recent_workflows.length === 0 ? (
                <div className="mt-4">
                  <EmptyState
                    title="No workflows yet"
                    description="Start a new engineering workflow for any repository where you hold WRITE access."
                  />
                </div>
              ) : (
                <div
                  className="table-scroll-region mt-4"
                  role="region"
                  aria-labelledby="recent-workflows-heading"
                  tabIndex={0}
                >
                  <table className="w-full min-w-[30rem] text-left text-sm">
                    <thead className="border-b border-slate-200 text-xs uppercase text-slate-500 dark:border-slate-800 dark:text-slate-400">
                      <tr>
                        <th scope="col" className="py-2 pr-3 font-semibold">
                          Workflow
                        </th>
                        <th scope="col" className="px-3 py-2 font-semibold">
                          Repository
                        </th>
                        <th scope="col" className="px-3 py-2 font-semibold">
                          Stage
                        </th>
                        <th scope="col" className="pl-3 py-2 font-semibold">
                          Status
                        </th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                      {data.recent_workflows.map((wf) => (
                        <tr key={wf.workflow_id}>
                          <td className="py-2.5 pr-3">
                            <Link
                              to={`/workflows/${encodeURIComponent(wf.workflow_id)}`}
                              className="font-mono text-xs font-semibold text-indigo-600 hover:underline dark:text-indigo-400"
                            >
                              {wf.issue_reference}
                            </Link>
                          </td>
                          <td className="px-3 py-2.5 font-mono text-xs text-slate-700 dark:text-slate-300">
                            {wf.repository_reference}
                          </td>
                          <td className="px-3 py-2.5 text-xs text-slate-600 dark:text-slate-300">
                            {wf.current_stage ?? '—'}
                          </td>
                          <td className="pl-3 py-2.5">
                            <StatusBadge status={wf.status} />
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </section>
          </div>

          <div className="grid gap-6 lg:grid-cols-2">
            <section className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
              <div className="flex items-center justify-between">
                <h2 className="text-base font-semibold text-slate-900 dark:text-white">
                  Recent Sandboxed Executions
                </h2>
                <Link
                  to="/executions"
                  className="inline-flex items-center gap-1 text-xs font-medium text-indigo-600 hover:underline dark:text-indigo-400"
                >
                  Inspect all <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
                </Link>
              </div>
              {data.recent_executions.length === 0 ? (
                <p className="mt-4 text-sm text-slate-500 dark:text-slate-400">
                  No verification executions recorded for your authorized repositories.
                </p>
              ) : (
                <ul className="mt-4 divide-y divide-slate-100 dark:divide-slate-800">
                  {data.recent_executions.map((exec) => (
                    <li
                      key={exec.execution_id}
                      className="flex flex-wrap items-center justify-between gap-2 py-2.5 text-sm"
                    >
                      <div>
                        <span className="font-mono text-xs font-semibold text-slate-900 dark:text-white">
                          {exec.execution_id}
                        </span>
                        <span className="ml-2 font-mono text-xs text-slate-500 dark:text-slate-400">
                          {exec.repository_id}
                        </span>
                      </div>
                      <div className="flex items-center gap-2">
                        <span className="text-xs text-slate-500 dark:text-slate-400">
                          {exec.failures_count} failure(s)
                        </span>
                        <StatusBadge
                          status={exec.verification_passed ? 'passed' : 'failed'}
                          tone={exec.verification_passed ? 'success' : 'danger'}
                        />
                      </div>
                    </li>
                  ))}
                </ul>
              )}
            </section>

            <section className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
              <h2 className="text-base font-semibold text-slate-900 dark:text-white">
                Recent Governance Activity
              </h2>
              {data.recent_activity.length === 0 ? (
                <p className="mt-4 text-sm text-slate-500 dark:text-slate-400">
                  No recent governance audit events for your repositories.
                </p>
              ) : (
                <ul className="mt-4 space-y-3">
                  {data.recent_activity.map((event) => (
                    <li
                      key={event.id}
                      className="rounded-lg border border-slate-100 bg-slate-50/60 p-3 text-xs dark:border-slate-800 dark:bg-slate-800/40"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <span className="font-mono font-semibold text-slate-800 dark:text-slate-200">
                          {event.kind} • {event.status}
                        </span>
                        <span className="text-slate-500 dark:text-slate-400">
                          {formatTimestamp(event.timestamp)}
                        </span>
                      </div>
                      <p className="mt-1 text-slate-600 dark:text-slate-300">{event.title}</p>
                      <div className="mt-1 font-mono text-[11px] text-slate-500 dark:text-slate-400">
                        {event.repository_id}
                        {event.actor_id ? ` • ${event.actor_id}` : ''}
                      </div>
                    </li>
                  ))}
                </ul>
              )}
            </section>
          </div>
        </>
      ) : null}
    </div>
  );
}
