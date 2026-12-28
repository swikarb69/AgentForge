import { useId, useState } from 'react';
import type { FormEvent } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Link, useNavigate } from 'react-router-dom';
import { ArrowLeft } from 'lucide-react';
import { ErrorState, LoadingSkeleton } from '@/components/ui/StateViews';
import { createApprovalRequest } from '@/lib/api/approvals';
import { fetchAuthorizedRepositories } from '@/lib/api/repositories';
import { CreateApprovalSchema, type RiskLevel } from '@/types/api';

export function CreateApprovalPage() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const reposQuery = useQuery({
    queryKey: ['repositories', 'directory'],
    queryFn: () => fetchAuthorizedRepositories(),
  });

  const writableRepos = (reposQuery.data?.repositories ?? []).filter((r) => r.can_write);

  const [repositoryId, setRepositoryId] = useState('');
  const [candidateId, setCandidateId] = useState('');
  const [targetBranch, setTargetBranch] = useState('main');
  const [patchHash, setPatchHash] = useState('');
  const [riskLevel, setRiskLevel] = useState<RiskLevel>('medium');
  const [artifactId, setArtifactId] = useState('');
  const [artifactVersion, setArtifactVersion] = useState('1');
  const [planId, setPlanId] = useState('');
  const [generationId, setGenerationId] = useState('');
  const [executionId, setExecutionId] = useState('');
  const [errors, setErrors] = useState<Record<string, string>>({});

  const repoSelectId = useId();
  const candidateInputId = useId();
  const branchInputId = useId();
  const patchHashInputId = useId();
  const riskSelectId = useId();
  const artifactIdInputId = useId();
  const artifactVersionInputId = useId();
  const planIdInputId = useId();
  const genIdInputId = useId();
  const execIdInputId = useId();

  const createMutation = useMutation({
    mutationFn: createApprovalRequest,
    onSuccess: (created) => {
      void queryClient.invalidateQueries({ queryKey: ['approvals'] });
      void queryClient.invalidateQueries({ queryKey: ['dashboard', 'summary'] });
      navigate(`/approvals/${encodeURIComponent(created.approval_id)}`);
    },
  });

  function clearError(field: string) {
    setErrors((prev) => {
      if (!prev[field]) return prev;
      const next = { ...prev };
      delete next[field];
      return next;
    });
  }

  function handleSubmit(e: FormEvent) {
    e.preventDefault();
    const resolvedRepo = repositoryId || writableRepos[0]?.repository_id || '';
    const parsed = CreateApprovalSchema.safeParse({
      repository_id: resolvedRepo,
      release_candidate_id: candidateId,
      target_branch: targetBranch,
      patch_hash: patchHash,
      risk_level: riskLevel,
      artifact_id: artifactId || undefined,
      artifact_version: artifactVersion,
      plan_id: planId || undefined,
      generation_id: generationId || undefined,
      execution_id: executionId || undefined,
    });

    if (!parsed.success) {
      const nextErrors: Record<string, string> = {};
      for (const issue of parsed.error.issues) {
        const key = String(issue.path[0] ?? 'form');
        if (!nextErrors[key]) {
          nextErrors[key] = issue.message;
        }
      }
      setErrors(nextErrors);
      return;
    }

    setErrors({});
    createMutation.mutate({
      repository_id: parsed.data.repository_id,
      release_candidate_id: parsed.data.release_candidate_id,
      risk_level: parsed.data.risk_level,
      artifact_binding: {
        patch_hash: parsed.data.patch_hash,
        target_branch: parsed.data.target_branch,
        artifact_id: parsed.data.artifact_id ?? null,
        artifact_version: parsed.data.artifact_version,
        plan_id: parsed.data.plan_id ?? null,
      },
      plan_id: parsed.data.plan_id ?? null,
      generation_id: parsed.data.generation_id ?? null,
      execution_id: parsed.data.execution_id ?? null,
    });
  }

  return (
    <div className="mx-auto max-w-3xl space-y-6">
      <div>
        <Link
          to="/approvals"
          className="inline-flex items-center gap-1 text-xs font-medium text-indigo-600 hover:underline dark:text-indigo-400"
        >
          <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
          Back to Approvals
        </Link>
        <h1 className="mt-1 text-2xl font-bold tracking-tight text-slate-900 dark:text-white">
          Create Approval Request
        </h1>
        <p className="mt-1 text-sm text-slate-600 dark:text-slate-400">
          Bind a release candidate to its exact SHA-256 patch digest and verified artifact evidence.
          Session identity and CSRF headers are verified automatically by the BFF.
        </p>
      </div>

      {reposQuery.isPending ? (
        <LoadingSkeleton lines={4} label="Loading repository ACLs" />
      ) : reposQuery.isError ? (
        <ErrorState error={reposQuery.error} />
      ) : writableRepos.length === 0 ? (
        <ErrorState
          title="No writable repositories available"
          message="Your authenticated identity does not hold WRITE permission on any repository. Request WRITE ACL before creating approval requests."
        />
      ) : (
        <form
          onSubmit={handleSubmit}
          noValidate
          className="space-y-5 rounded-xl border border-slate-200 bg-white p-6 dark:border-slate-800 dark:bg-slate-900"
        >
          <div className="grid gap-4 sm:grid-cols-2">
            <div>
              <label
                htmlFor={repoSelectId}
                className="block text-xs font-medium text-slate-700 dark:text-slate-300"
              >
                Repository *
              </label>
              <select
                id={repoSelectId}
                value={repositoryId || writableRepos[0]?.repository_id || ''}
                onChange={(e) => {
                  setRepositoryId(e.target.value);
                  clearError('repository_id');
                }}
                aria-invalid={Boolean(errors.repository_id)}
                className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
              >
                {writableRepos.map((repo) => (
                  <option key={repo.repository_id} value={repo.repository_id}>
                    {repo.repository_id}
                  </option>
                ))}
              </select>
              {errors.repository_id ? (
                <p className="mt-1 text-xs text-rose-600">{errors.repository_id}</p>
              ) : null}
            </div>

            <div>
              <label
                htmlFor={candidateInputId}
                className="block text-xs font-medium text-slate-700 dark:text-slate-300"
              >
                Release Candidate ID *
              </label>
              <input
                id={candidateInputId}
                type="text"
                value={candidateId}
                onChange={(e) => {
                  setCandidateId(e.target.value);
                  clearError('release_candidate_id');
                }}
                aria-invalid={Boolean(errors.release_candidate_id)}
                placeholder="e.g. rc-2026-001"
                className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
              />
              {errors.release_candidate_id ? (
                <p className="mt-1 text-xs text-rose-600">{errors.release_candidate_id}</p>
              ) : null}
            </div>

            <div>
              <label
                htmlFor={branchInputId}
                className="block text-xs font-medium text-slate-700 dark:text-slate-300"
              >
                Target Branch *
              </label>
              <input
                id={branchInputId}
                type="text"
                value={targetBranch}
                onChange={(e) => {
                  setTargetBranch(e.target.value);
                  clearError('target_branch');
                }}
                aria-invalid={Boolean(errors.target_branch)}
                className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
              />
              {errors.target_branch ? (
                <p className="mt-1 text-xs text-rose-600">{errors.target_branch}</p>
              ) : null}
            </div>

            <div>
              <label
                htmlFor={riskSelectId}
                className="block text-xs font-medium text-slate-700 dark:text-slate-300"
              >
                Risk Level *
              </label>
              <select
                id={riskSelectId}
                value={riskLevel}
                onChange={(e) => setRiskLevel(e.target.value as RiskLevel)}
                className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
              >
                <option value="low">Low</option>
                <option value="medium">Medium</option>
                <option value="high">High</option>
                <option value="critical">Critical</option>
              </select>
            </div>
          </div>

          <div>
            <label
              htmlFor={patchHashInputId}
              className="block text-xs font-medium text-slate-700 dark:text-slate-300"
            >
              Patch SHA-256 Digest (64 hex chars) *
            </label>
            <input
              id={patchHashInputId}
              type="text"
              value={patchHash}
              onChange={(e) => {
                setPatchHash(e.target.value);
                clearError('patch_hash');
              }}
              aria-invalid={Boolean(errors.patch_hash)}
              placeholder="e.g. a3b9... (64 hexadecimal characters)"
              className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
            />
            {errors.patch_hash ? (
              <p className="mt-1 text-xs text-rose-600">{errors.patch_hash}</p>
            ) : null}
          </div>

          <div className="grid gap-4 sm:grid-cols-2">
            <div>
              <label
                htmlFor={artifactIdInputId}
                className="block text-xs font-medium text-slate-700 dark:text-slate-300"
              >
                Vault Artifact ID
              </label>
              <input
                id={artifactIdInputId}
                type="text"
                value={artifactId}
                onChange={(e) => setArtifactId(e.target.value)}
                placeholder="Optional vault artifact ID"
                className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
              />
            </div>

            <div>
              <label
                htmlFor={artifactVersionInputId}
                className="block text-xs font-medium text-slate-700 dark:text-slate-300"
              >
                Artifact Version *
              </label>
              <input
                id={artifactVersionInputId}
                type="number"
                min={1}
                step={1}
                value={artifactVersion}
                onChange={(e) => {
                  setArtifactVersion(e.target.value);
                  clearError('artifact_version');
                }}
                aria-invalid={Boolean(errors.artifact_version)}
                className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
              />
              {errors.artifact_version ? (
                <p className="mt-1 text-xs text-rose-600">{errors.artifact_version}</p>
              ) : null}
            </div>

            <div>
              <label
                htmlFor={planIdInputId}
                className="block text-xs font-medium text-slate-700 dark:text-slate-300"
              >
                Plan ID
              </label>
              <input
                id={planIdInputId}
                type="text"
                value={planId}
                onChange={(e) => setPlanId(e.target.value)}
                className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
              />
            </div>

            <div>
              <label
                htmlFor={genIdInputId}
                className="block text-xs font-medium text-slate-700 dark:text-slate-300"
              >
                Generation ID
              </label>
              <input
                id={genIdInputId}
                type="text"
                value={generationId}
                onChange={(e) => setGenerationId(e.target.value)}
                className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
              />
            </div>

            <div className="sm:col-span-2">
              <label
                htmlFor={execIdInputId}
                className="block text-xs font-medium text-slate-700 dark:text-slate-300"
              >
                Execution / Verification ID
              </label>
              <input
                id={execIdInputId}
                type="text"
                value={executionId}
                onChange={(e) => setExecutionId(e.target.value)}
                className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
              />
            </div>
          </div>

          {createMutation.isError ? (
            <ErrorState error={createMutation.error} title="Failed to create approval request" />
          ) : null}

          <div className="flex flex-wrap justify-end gap-3 border-t border-slate-200 pt-4 dark:border-slate-800">
            <Link
              to="/approvals"
              className="rounded-lg border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200"
            >
              Cancel
            </Link>
            <button
              type="submit"
              disabled={createMutation.isPending}
              className="rounded-lg bg-indigo-600 px-4 py-2 text-sm font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
            >
              {createMutation.isPending ? 'Submitting…' : 'Submit Approval Request'}
            </button>
          </div>
        </form>
      )}
    </div>
  );
}
