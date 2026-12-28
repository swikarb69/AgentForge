import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Eye } from 'lucide-react';
import { EmptyState, ErrorState, LoadingSkeleton } from '@/components/ui/StateViews';
import { StatusBadge } from '@/components/ui/StatusBadge';
import { fetchExecutionReport, fetchExecutionSummaries } from '@/lib/api/executions';
import { formatDurationSeconds, formatTimestamp } from '@/lib/format';

export function ExecutionsPage() {
  const [selectedExecutionId, setSelectedExecutionId] = useState<string | null>(null);

  const summariesQuery = useQuery({
    queryKey: ['executions', 'summaries'],
    queryFn: fetchExecutionSummaries,
  });

  const detailQuery = useQuery({
    queryKey: ['executions', 'report', selectedExecutionId],
    queryFn: () => fetchExecutionReport(selectedExecutionId!),
    enabled: Boolean(selectedExecutionId),
  });

  const summaries = summariesQuery.data ?? [];

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-bold tracking-tight text-slate-900 dark:text-white">
          Sandboxed Executions
        </h1>
        <p className="mt-1 text-sm text-slate-600 dark:text-slate-400">
          Verification summaries executed inside isolated container sandboxes. Internal host paths
          and broker secrets are strictly omitted.
        </p>
      </div>

      {summariesQuery.isPending ? (
        <LoadingSkeleton lines={5} label="Loading execution summaries" />
      ) : summariesQuery.isError ? (
        <ErrorState
          title="Could not load execution summaries"
          error={summariesQuery.error}
          onRetry={() => void summariesQuery.refetch()}
        />
      ) : summaries.length === 0 ? (
        <EmptyState
          title="No execution summaries found"
          description="Verification runs for your authorized repositories will appear here."
        />
      ) : (
        <div className="grid gap-6 lg:grid-cols-3">
          <section className="rounded-xl border border-slate-200 bg-white p-5 lg:col-span-2 dark:border-slate-800 dark:bg-slate-900">
            <h2
              id="exec-table-heading"
              className="mb-3 text-base font-semibold text-slate-900 dark:text-white"
            >
              Execution Reports ({summaries.length})
            </h2>
            <div
              className="table-scroll-region"
              role="region"
              aria-labelledby="exec-table-heading"
              tabIndex={0}
            >
              <table className="w-full min-w-[36rem] text-left text-sm">
                <thead className="border-b border-slate-200 text-xs uppercase text-slate-500 dark:border-slate-800 dark:text-slate-400">
                  <tr>
                    <th scope="col" className="py-2.5 pr-3 font-semibold">
                      Execution ID
                    </th>
                    <th scope="col" className="px-3 py-2.5 font-semibold">
                      Repository
                    </th>
                    <th scope="col" className="px-3 py-2.5 font-semibold">
                      Verification
                    </th>
                    <th scope="col" className="px-3 py-2.5 font-semibold">
                      Duration
                    </th>
                    <th scope="col" className="pl-3 py-2.5 font-semibold">
                      Inspect
                    </th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                  {summaries.map((item) => (
                    <tr key={item.execution_id}>
                      <td className="py-3 pr-3 font-mono text-xs font-semibold text-slate-900 dark:text-white">
                        {item.execution_id}
                      </td>
                      <td className="px-3 py-3 font-mono text-xs text-slate-700 dark:text-slate-300">
                        {item.repository_id}
                      </td>
                      <td className="px-3 py-3">
                        <StatusBadge
                          status={item.verification_passed ? 'passed' : 'failed'}
                          tone={item.verification_passed ? 'success' : 'danger'}
                        />
                      </td>
                      <td className="px-3 py-3 text-xs text-slate-500 dark:text-slate-400">
                        {formatDurationSeconds(item.duration_seconds)}
                      </td>
                      <td className="pl-3 py-3">
                        <button
                          type="button"
                          onClick={() => setSelectedExecutionId(item.execution_id)}
                          className="inline-flex items-center gap-1 rounded border border-slate-300 px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800"
                        >
                          <Eye className="h-3.5 w-3.5" aria-hidden="true" />
                          Details
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>

          <section className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
            <h2 className="text-base font-semibold text-slate-900 dark:text-white">
              Report Details
            </h2>
            {!selectedExecutionId ? (
              <p className="mt-3 text-sm text-slate-500 dark:text-slate-400">
                Select an execution row to inspect safe test output and verification checks.
              </p>
            ) : detailQuery.isPending ? (
              <div className="mt-4">
                <LoadingSkeleton lines={4} label="Loading execution report" />
              </div>
            ) : detailQuery.isError ? (
              <div className="mt-4">
                <ErrorState error={detailQuery.error} />
              </div>
            ) : detailQuery.data ? (
              <div className="mt-4 space-y-3 text-xs">
                <div className="font-mono font-semibold text-slate-900 dark:text-white">
                  {detailQuery.data.execution_id}
                </div>
                <div className="text-slate-500 dark:text-slate-400">
                  {formatTimestamp(detailQuery.data.created_at)}
                  {detailQuery.data.execution_result?.duration_seconds !== null &&
                  detailQuery.data.execution_result?.duration_seconds !== undefined
                    ? ` • ${formatDurationSeconds(detailQuery.data.execution_result.duration_seconds)}`
                    : ''}
                  {detailQuery.data.execution_result?.test_summary
                    ? ` • ${detailQuery.data.execution_result.test_summary.passed}/${detailQuery.data.execution_result.test_summary.total} passed (${detailQuery.data.execution_result.test_summary.failed} failed)`
                    : ''}
                </div>
                <div className="flex flex-wrap gap-2">
                  <StatusBadge
                    status={detailQuery.data.patch_applied ? 'patch_applied' : 'no_patch'}
                    tone="info"
                  />
                  <StatusBadge
                    status={detailQuery.data.tests_executed ? 'tests_executed' : 'tests_skipped'}
                    tone="info"
                  />
                </div>
                {detailQuery.data.failures.length > 0 ? (
                  <div>
                    <div className="font-semibold text-rose-700 dark:text-rose-300">Failures</div>
                    <ul className="mt-1 list-disc space-y-1 pl-4 text-rose-700 dark:text-rose-300">
                      {detailQuery.data.failures.map((f, idx) => (
                        <li key={idx}>{f}</li>
                      ))}
                    </ul>
                  </div>
                ) : null}
                {detailQuery.data.warnings.length > 0 ? (
                  <div>
                    <div className="font-semibold text-amber-700 dark:text-amber-300">Warnings</div>
                    <ul className="mt-1 list-disc space-y-1 pl-4 text-amber-700 dark:text-amber-300">
                      {detailQuery.data.warnings.map((w, idx) => (
                        <li key={idx}>{w}</li>
                      ))}
                    </ul>
                  </div>
                ) : null}
              </div>
            ) : null}
          </section>
        </div>
      )}
    </div>
  );
}
