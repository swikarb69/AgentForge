import { useId, useState } from 'react';
import type { FormEvent } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Link, useSearchParams } from 'react-router-dom';
import { Pause, Play, Plus, XCircle } from 'lucide-react';
import { ConfirmDialog } from '@/components/ui/ConfirmDialog';
import { EmptyState, ErrorState, LoadingSkeleton } from '@/components/ui/StateViews';
import { StatusBadge } from '@/components/ui/StatusBadge';
import { fetchAuthorizedRepositories } from '@/lib/api/repositories';
import {
  cancelWorkflow,
  createWorkflow,
  fetchWorkflows,
  pauseWorkflow,
  resumeWorkflow,
} from '@/lib/api/workflows';
import { useAuth } from '@/lib/auth/AuthContext';
import { formatTimestamp } from '@/lib/format';
import { CreateWorkflowSchema } from '@/types/api';

const TERMINAL_STATUSES = new Set(['completed', 'failed', 'cancelled', 'blocked']);

export function WorkflowsPage() {
  const { session, hasRepositoryPermission } = useAuth();
  const queryClient = useQueryClient();
  const [searchParams] = useSearchParams();

  const [statusFilter, setStatusFilter] = useState('');
  const [showCreateForm, setShowCreateForm] = useState(Boolean(searchParams.get('repository_id')));
  const [repositoryId, setRepositoryId] = useState(searchParams.get('repository_id') ?? '');
  const [issueReference, setIssueReference] = useState('');
  const [targetBranch, setTargetBranch] = useState('main');
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});
  const [cancelTargetId, setCancelTargetId] = useState<string | null>(null);
  const [actionBanner, setActionBanner] = useState<string | null>(null);

  const filterId = useId();
  const repoSelectId = useId();
  const issueInputId = useId();
  const branchInputId = useId();

  const reposQuery = useQuery({
    queryKey: ['repositories', 'directory'],
    queryFn: () => fetchAuthorizedRepositories(),
  });

  const writableRepos = (reposQuery.data?.repositories ?? []).filter((r) => r.can_write);

  const workflowsQuery = useQuery({
    queryKey: ['workflows', statusFilter],
    queryFn: () => fetchWorkflows(statusFilter ? { status: statusFilter } : undefined),
    refetchInterval: (query) => {
      const items = query.state.data?.items ?? [];
      const hasActive = items.some((wf) => !TERMINAL_STATUSES.has(wf.status));
      return hasActive ? 5_000 : false;
    },
  });

  const createMutation = useMutation({
    mutationFn: createWorkflow,
    onSuccess: (created) => {
      setShowCreateForm(false);
      setIssueReference('');
      setFieldErrors({});
      setActionBanner(
        `Workflow ${created.workflow_id} created for ${created.repository_reference}.`,
      );
      void queryClient.invalidateQueries({ queryKey: ['workflows'] });
      void queryClient.invalidateQueries({ queryKey: ['dashboard', 'summary'] });
    },
  });

  const pauseMutation = useMutation({
    mutationFn: (workflowId: string) =>
      pauseWorkflow(workflowId, { reason: 'Paused via Governance UI', actor: session?.actor_id }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['workflows'] });
    },
  });

  const resumeMutation = useMutation({
    mutationFn: (workflowId: string) =>
      resumeWorkflow(workflowId, { reason: 'Resumed via Governance UI', actor: session?.actor_id }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['workflows'] });
    },
  });

  const cancelMutation = useMutation({
    mutationFn: (workflowId: string) =>
      cancelWorkflow(workflowId, {
        reason: 'Cancelled by authorized operator',
        actor: session?.actor_id,
      }),
    onSuccess: () => {
      setCancelTargetId(null);
      void queryClient.invalidateQueries({ queryKey: ['workflows'] });
      void queryClient.invalidateQueries({ queryKey: ['dashboard', 'summary'] });
    },
  });

  function handleCreateSubmit(e: FormEvent) {
    e.preventDefault();
    const effectiveRepo = repositoryId || writableRepos[0]?.repository_id || '';
    const parsed = CreateWorkflowSchema.safeParse({
      repository_id: effectiveRepo,
      issue_reference: issueReference,
      requested_by: session?.actor_id ?? '',
      target_branch: targetBranch,
    });
    if (!parsed.success) {
      const nextErrors: Record<string, string> = {};
      for (const issue of parsed.error.issues) {
        const key = String(issue.path[0] ?? 'form');
        nextErrors[key] = issue.message;
      }
      setFieldErrors(nextErrors);
      return;
    }
    setFieldErrors({});
    createMutation.mutate(parsed.data);
  }

  const workflows = workflowsQuery.data?.items ?? [];

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-slate-900 dark:text-white">
            Workflows
          </h1>
          <p className="mt-1 text-sm text-slate-600 dark:text-slate-400">
            Autonomous issue-to-patch pipelines gated by repository ACLs and human approval.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-3">
          <div>
            <label htmlFor={filterId} className="visually-hidden">
              Filter by workflow status
            </label>
            <select
              id={filterId}
              value={statusFilter}
              onChange={(e) => setStatusFilter(e.target.value)}
              className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
            >
              <option value="">All statuses</option>
              <option value="created">Created</option>
              <option value="queued">Queued</option>
              <option value="running">Running</option>
              <option value="retrying">Retrying</option>
              <option value="waiting_for_approval">Waiting for Approval</option>
              <option value="paused">Paused</option>
              <option value="completed">Completed</option>
              <option value="failed">Failed</option>
              <option value="blocked">Blocked</option>
              <option value="cancelled">Cancelled</option>
            </select>
          </div>

          <button
            type="button"
            onClick={() => setShowCreateForm((prev) => !prev)}
            className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-sm font-semibold text-white hover:bg-indigo-700"
          >
            <Plus className="h-4 w-4" aria-hidden="true" />
            New Workflow
          </button>
        </div>
      </div>

      {actionBanner ? (
        <div
          role="status"
          aria-live="polite"
          className="rounded-xl border border-emerald-200 bg-emerald-50 p-3 text-sm text-emerald-900 dark:border-emerald-800 dark:bg-emerald-950/40 dark:text-emerald-200"
        >
          {actionBanner}
        </div>
      ) : null}

      {showCreateForm ? (
        <section className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
          <h2 className="text-base font-semibold text-slate-900 dark:text-white">
            Start New Engineering Workflow
          </h2>
          {writableRepos.length === 0 ? (
            <p className="mt-2 text-sm text-amber-700 dark:text-amber-300">
              You do not currently have <code className="font-mono">WRITE</code> permission on any
              repository. Contact an administrator to request write access.
            </p>
          ) : (
            <form
              onSubmit={handleCreateSubmit}
              noValidate
              className="mt-4 grid gap-4 sm:grid-cols-3"
            >
              <div>
                <label
                  htmlFor={repoSelectId}
                  className="block text-xs font-medium text-slate-700 dark:text-slate-300"
                >
                  Repository (WRITE ACL required)
                </label>
                <select
                  id={repoSelectId}
                  value={repositoryId || writableRepos[0]?.repository_id || ''}
                  onChange={(e) => {
                    setRepositoryId(e.target.value);
                    setFieldErrors((prev) => ({ ...prev, repository_id: '' }));
                  }}
                  aria-invalid={Boolean(fieldErrors.repository_id)}
                  className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                >
                  {writableRepos.map((repo) => (
                    <option key={repo.repository_id} value={repo.repository_id}>
                      {repo.repository_id}
                    </option>
                  ))}
                </select>
                {fieldErrors.repository_id ? (
                  <p className="mt-1 text-xs text-rose-600">{fieldErrors.repository_id}</p>
                ) : null}
              </div>

              <div>
                <label
                  htmlFor={issueInputId}
                  className="block text-xs font-medium text-slate-700 dark:text-slate-300"
                >
                  Issue Reference
                </label>
                <input
                  id={issueInputId}
                  type="text"
                  value={issueReference}
                  onChange={(e) => {
                    setIssueReference(e.target.value);
                    setFieldErrors((prev) => ({ ...prev, issue_reference: '' }));
                  }}
                  aria-invalid={Boolean(fieldErrors.issue_reference)}
                  placeholder="e.g. ISSUE-104"
                  className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                />
                {fieldErrors.issue_reference ? (
                  <p className="mt-1 text-xs text-rose-600">{fieldErrors.issue_reference}</p>
                ) : null}
              </div>

              <div>
                <label
                  htmlFor={branchInputId}
                  className="block text-xs font-medium text-slate-700 dark:text-slate-300"
                >
                  Target Branch
                </label>
                <input
                  id={branchInputId}
                  type="text"
                  value={targetBranch}
                  onChange={(e) => {
                    setTargetBranch(e.target.value);
                    setFieldErrors((prev) => ({ ...prev, target_branch: '' }));
                  }}
                  aria-invalid={Boolean(fieldErrors.target_branch)}
                  className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                />
                {fieldErrors.target_branch ? (
                  <p className="mt-1 text-xs text-rose-600">{fieldErrors.target_branch}</p>
                ) : null}
              </div>

              <div className="sm:col-span-3 flex flex-wrap gap-2">
                <button
                  type="submit"
                  disabled={createMutation.isPending}
                  className="rounded-lg bg-indigo-600 px-4 py-2 text-sm font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
                >
                  {createMutation.isPending ? 'Creating…' : 'Create Workflow'}
                </button>
                <button
                  type="button"
                  onClick={() => setShowCreateForm(false)}
                  className="rounded-lg border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200"
                >
                  Close
                </button>
              </div>
            </form>
          )}
          {createMutation.isError ? (
            <div className="mt-4">
              <ErrorState error={createMutation.error} title="Unable to create workflow" />
            </div>
          ) : null}
        </section>
      ) : null}

      {workflowsQuery.isPending ? (
        <LoadingSkeleton lines={5} label="Loading workflows" />
      ) : workflowsQuery.isError ? (
        <ErrorState
          title="Failed to load workflows"
          error={workflowsQuery.error}
          onRetry={() => void workflowsQuery.refetch()}
        />
      ) : workflows.length === 0 ? (
        <EmptyState
          title="No workflows found"
          description="No workflows match your repository permissions and active status filter."
        />
      ) : (
        <section className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
          <h2
            id="workflows-table-heading"
            className="mb-3 text-base font-semibold text-slate-900 dark:text-white"
          >
            Workflow Runs ({workflowsQuery.data?.total ?? workflows.length})
          </h2>
          <div
            className="table-scroll-region"
            role="region"
            aria-labelledby="workflows-table-heading"
            tabIndex={0}
          >
            <table className="w-full min-w-[44rem] text-left text-sm">
              <thead className="border-b border-slate-200 text-xs uppercase text-slate-500 dark:border-slate-800 dark:text-slate-400">
                <tr>
                  <th scope="col" className="py-2.5 pr-4 font-semibold">
                    Issue / ID
                  </th>
                  <th scope="col" className="px-3 py-2.5 font-semibold">
                    Repository
                  </th>
                  <th scope="col" className="px-3 py-2.5 font-semibold">
                    Stage
                  </th>
                  <th scope="col" className="px-3 py-2.5 font-semibold">
                    Status
                  </th>
                  <th scope="col" className="px-3 py-2.5 font-semibold">
                    Updated
                  </th>
                  <th scope="col" className="pl-3 py-2.5 font-semibold">
                    Controls
                  </th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                {workflows.map((wf) => {
                  const canWrite = hasRepositoryPermission(wf.repository_reference, 'write');
                  const isTerminal = TERMINAL_STATUSES.has(wf.status);
                  return (
                    <tr key={wf.workflow_id}>
                      <td className="py-3 pr-4">
                        <Link
                          to={`/workflows/${encodeURIComponent(wf.workflow_id)}`}
                          className="font-mono text-xs font-semibold text-indigo-600 hover:underline dark:text-indigo-400"
                        >
                          {wf.issue_reference}
                        </Link>
                        <div className="font-mono text-[11px] text-slate-500 dark:text-slate-400">
                          {wf.workflow_id}
                        </div>
                      </td>
                      <td className="px-3 py-3 font-mono text-xs text-slate-800 dark:text-slate-200">
                        {wf.repository_reference}
                      </td>
                      <td className="px-3 py-3 text-xs text-slate-600 dark:text-slate-300">
                        {wf.current_stage ?? '—'}
                      </td>
                      <td className="px-3 py-3">
                        <StatusBadge status={wf.status} />
                      </td>
                      <td className="px-3 py-3 text-xs text-slate-500 dark:text-slate-400">
                        {formatTimestamp(wf.last_updated_at)}
                      </td>
                      <td className="pl-3 py-3">
                        {canWrite && !isTerminal ? (
                          <div className="flex flex-wrap gap-1.5">
                            {wf.status === 'paused' ? (
                              <button
                                type="button"
                                onClick={() => resumeMutation.mutate(wf.workflow_id)}
                                disabled={resumeMutation.isPending}
                                className="inline-flex items-center gap-1 rounded border border-slate-300 px-2 py-1 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800"
                              >
                                <Play className="h-3 w-3" aria-hidden="true" />
                                Resume
                              </button>
                            ) : (
                              <button
                                type="button"
                                onClick={() => pauseMutation.mutate(wf.workflow_id)}
                                disabled={pauseMutation.isPending}
                                className="inline-flex items-center gap-1 rounded border border-slate-300 px-2 py-1 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800"
                              >
                                <Pause className="h-3 w-3" aria-hidden="true" />
                                Pause
                              </button>
                            )}
                            <button
                              type="button"
                              onClick={() => setCancelTargetId(wf.workflow_id)}
                              className="inline-flex items-center gap-1 rounded border border-rose-300 px-2 py-1 text-xs font-medium text-rose-700 hover:bg-rose-50 dark:border-rose-800 dark:text-rose-300 dark:hover:bg-rose-950/40"
                            >
                              <XCircle className="h-3 w-3" aria-hidden="true" />
                              Cancel
                            </button>
                          </div>
                        ) : (
                          <Link
                            to={`/workflows/${encodeURIComponent(wf.workflow_id)}`}
                            className="text-xs font-medium text-indigo-600 hover:underline dark:text-indigo-400"
                          >
                            Inspect
                          </Link>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </section>
      )}

      <ConfirmDialog
        open={Boolean(cancelTargetId)}
        title="Cancel Workflow Run"
        description={`Confirm cancelling workflow ${cancelTargetId ?? ''}? This stops pending execution stages and marks the workflow cancelled.`}
        confirmLabel="Confirm Cancellation"
        destructive
        isSubmitting={cancelMutation.isPending}
        onConfirm={() => {
          if (cancelTargetId) {
            cancelMutation.mutate(cancelTargetId);
          }
        }}
        onCancel={() => setCancelTargetId(null)}
      />
    </div>
  );
}
