import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Link, useParams } from 'react-router-dom';
import { ArrowLeft, Pause, Play, ShieldCheck, XCircle } from 'lucide-react';
import { ConfirmDialog } from '@/components/ui/ConfirmDialog';
import { ErrorState, LoadingSkeleton } from '@/components/ui/StateViews';
import { StatusBadge } from '@/components/ui/StatusBadge';
import {
  cancelWorkflow,
  fetchWorkflow,
  fetchWorkflowContext,
  fetchWorkflowEvents,
  pauseWorkflow,
  resumeWorkflow,
} from '@/lib/api/workflows';
import { useAuth } from '@/lib/auth/AuthContext';
import { formatTimestamp } from '@/lib/format';

const TERMINAL_STATUSES = new Set(['completed', 'failed', 'cancelled', 'blocked']);

export function WorkflowDetailPage() {
  const { workflowId = '' } = useParams();
  const { session, hasRepositoryPermission } = useAuth();
  const queryClient = useQueryClient();
  const [confirmCancel, setConfirmCancel] = useState(false);

  const workflowQuery = useQuery({
    queryKey: ['workflows', workflowId],
    queryFn: () => fetchWorkflow(workflowId),
    enabled: Boolean(workflowId),
  });

  const contextQuery = useQuery({
    queryKey: ['workflows', workflowId, 'context'],
    queryFn: () => fetchWorkflowContext(workflowId),
    enabled: Boolean(workflowId),
  });

  const eventsQuery = useQuery({
    queryKey: ['workflows', workflowId, 'events'],
    queryFn: () => fetchWorkflowEvents(workflowId),
    enabled: Boolean(workflowId),
  });

  const pauseMutation = useMutation({
    mutationFn: () =>
      pauseWorkflow(workflowId, { reason: 'Paused by operator', actor: session?.actor_id }),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: ['workflows', workflowId] }),
  });

  const resumeMutation = useMutation({
    mutationFn: () =>
      resumeWorkflow(workflowId, { reason: 'Resumed by operator', actor: session?.actor_id }),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: ['workflows', workflowId] }),
  });

  const cancelMutation = useMutation({
    mutationFn: () =>
      cancelWorkflow(workflowId, { reason: 'Cancelled by operator', actor: session?.actor_id }),
    onSuccess: () => {
      setConfirmCancel(false);
      void queryClient.invalidateQueries({ queryKey: ['workflows', workflowId] });
    },
  });

  if (workflowQuery.isPending) {
    return <LoadingSkeleton lines={6} label="Loading workflow details" />;
  }

  if (workflowQuery.isError || !workflowQuery.data) {
    return (
      <div className="space-y-4">
        <Link
          to="/workflows"
          className="inline-flex items-center gap-1 text-sm font-medium text-indigo-600 hover:underline dark:text-indigo-400"
        >
          <ArrowLeft className="h-4 w-4" aria-hidden="true" />
          Back to Workflows
        </Link>
        <ErrorState
          title="Could not load workflow"
          error={workflowQuery.error}
          onRetry={() => void workflowQuery.refetch()}
        />
      </div>
    );
  }

  const wf = workflowQuery.data;
  const ctx = contextQuery.data;
  const artifacts = ctx?.artifacts;
  const events = eventsQuery.data ?? [];
  const canWrite = hasRepositoryPermission(wf.repository_reference, 'write');
  const isTerminal = TERMINAL_STATUSES.has(wf.status);

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <Link
            to="/workflows"
            className="inline-flex items-center gap-1 text-xs font-medium text-indigo-600 hover:underline dark:text-indigo-400"
          >
            <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
            Workflows
          </Link>
          <h1 className="mt-1 text-2xl font-bold tracking-tight text-slate-900 dark:text-white">
            Workflow {wf.issue_reference}
          </h1>
          <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-slate-500 dark:text-slate-400">
            <span className="font-mono">{wf.workflow_id}</span>
            <span>•</span>
            <span className="font-mono">{wf.repository_reference}</span>
            <span>•</span>
            <span>Branch: {wf.target_branch}</span>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <StatusBadge status={wf.status} />
          {canWrite && !isTerminal ? (
            <>
              {wf.status === 'paused' ? (
                <button
                  type="button"
                  onClick={() => resumeMutation.mutate()}
                  className="inline-flex items-center gap-1 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200"
                >
                  <Play className="h-3.5 w-3.5" aria-hidden="true" />
                  Resume
                </button>
              ) : (
                <button
                  type="button"
                  onClick={() => pauseMutation.mutate()}
                  className="inline-flex items-center gap-1 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200"
                >
                  <Pause className="h-3.5 w-3.5" aria-hidden="true" />
                  Pause
                </button>
              )}
              <button
                type="button"
                onClick={() => setConfirmCancel(true)}
                className="inline-flex items-center gap-1 rounded-lg bg-rose-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-rose-700"
              >
                <XCircle className="h-3.5 w-3.5" aria-hidden="true" />
                Cancel Workflow
              </button>
            </>
          ) : null}
        </div>
      </div>

      {wf.error_summary || wf.cancellation_reason ? (
        <div
          role="alert"
          className="rounded-xl border border-rose-200 bg-rose-50 p-4 text-sm text-rose-900 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
        >
          <strong>{wf.error_summary ? 'Failure reason:' : 'Cancellation reason:'}</strong>{' '}
          {wf.error_summary || wf.cancellation_reason}
        </div>
      ) : null}

      <div className="grid gap-6 lg:grid-cols-2">
        <section className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
          <h2 className="text-base font-semibold text-slate-900 dark:text-white">
            Pipeline Artifacts &amp; Governance Link
          </h2>
          {contextQuery.isPending ? (
            <div className="mt-4">
              <LoadingSkeleton lines={3} />
            </div>
          ) : contextQuery.isError ? (
            <div className="mt-4">
              <ErrorState error={contextQuery.error} />
            </div>
          ) : ctx ? (
            <dl className="mt-4 grid grid-cols-2 gap-4 text-xs">
              <div>
                <dt className="text-slate-500 dark:text-slate-400">Current Stage</dt>
                <dd className="mt-1 font-semibold text-slate-900 dark:text-white">
                  {wf.current_stage}
                </dd>
              </div>
              <div>
                <dt className="text-slate-500 dark:text-slate-400">Requested By</dt>
                <dd className="mt-1 font-mono text-slate-900 dark:text-white">{wf.requested_by}</dd>
              </div>
              <div>
                <dt className="text-slate-500 dark:text-slate-400">Plan ID</dt>
                <dd className="mt-1 font-mono text-slate-900 dark:text-white">
                  {artifacts?.implementation_plan_id ?? '—'}
                </dd>
              </div>
              <div>
                <dt className="text-slate-500 dark:text-slate-400">Generation ID</dt>
                <dd className="mt-1 font-mono text-slate-900 dark:text-white">
                  {artifacts?.generation_id ?? '—'}
                </dd>
              </div>
              <div>
                <dt className="text-slate-500 dark:text-slate-400">Execution ID</dt>
                <dd className="mt-1 font-mono text-slate-900 dark:text-white">
                  {artifacts?.execution_id ?? '—'}
                </dd>
              </div>
              <div>
                <dt className="text-slate-500 dark:text-slate-400">Approval Request</dt>
                <dd className="mt-1">
                  {artifacts?.approval_id ? (
                    <Link
                      to={`/approvals/${encodeURIComponent(artifacts.approval_id)}`}
                      className="inline-flex items-center gap-1 font-mono font-semibold text-indigo-600 hover:underline dark:text-indigo-400"
                    >
                      <ShieldCheck className="h-3.5 w-3.5" aria-hidden="true" />
                      {artifacts.approval_id}
                    </Link>
                  ) : (
                    <span className="font-mono text-slate-500">—</span>
                  )}
                </dd>
              </div>
            </dl>
          ) : null}
        </section>

        <section className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
          <h2 className="text-base font-semibold text-slate-900 dark:text-white">
            Stage Event Timeline ({events.length})
          </h2>
          {eventsQuery.isPending ? (
            <div className="mt-4">
              <LoadingSkeleton lines={4} />
            </div>
          ) : events.length === 0 ? (
            <p className="mt-4 text-sm text-slate-500 dark:text-slate-400">
              No workflow transition events recorded yet.
            </p>
          ) : (
            <ol className="mt-4 space-y-3">
              {events.map((ev) => (
                <li
                  key={ev.event_id}
                  className="rounded-lg border border-slate-100 bg-slate-50 p-3 text-xs dark:border-slate-800 dark:bg-slate-800/50"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="font-mono font-semibold text-slate-900 dark:text-white">
                      {ev.stage_type ?? 'workflow'} • {ev.event_type}
                    </span>
                    <span className="text-slate-500 dark:text-slate-400">
                      {formatTimestamp(ev.timestamp)}
                    </span>
                  </div>
                  <p className="mt-1 text-slate-700 dark:text-slate-300">
                    {ev.error ?? (ev.actor ? `Triggered by ${ev.actor}` : 'State transition event')}
                  </p>
                </li>
              ))}
            </ol>
          )}
        </section>
      </div>

      <ConfirmDialog
        open={confirmCancel}
        title="Cancel Workflow Run"
        description={`Confirm cancelling workflow ${wf.workflow_id}?`}
        confirmLabel="Confirm Cancellation"
        destructive
        isSubmitting={cancelMutation.isPending}
        onConfirm={() => cancelMutation.mutate()}
        onCancel={() => setConfirmCancel(false)}
      />
    </div>
  );
}
