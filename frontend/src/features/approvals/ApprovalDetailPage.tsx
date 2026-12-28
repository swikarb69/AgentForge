import { useId, useState } from 'react';
import type { FormEvent, KeyboardEvent } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Link, useParams } from 'react-router-dom';
import {
  AlertTriangle,
  ArrowLeft,
  CheckCircle2,
  ExternalLink,
  FileDiff,
  Lock,
  Rocket,
  ShieldCheck,
  XCircle,
} from 'lucide-react';
import { ConfirmDialog } from '@/components/ui/ConfirmDialog';
import { DiffViewer } from '@/components/ui/DiffViewer';
import { ErrorState, LoadingSkeleton } from '@/components/ui/StateViews';
import { StatusBadge } from '@/components/ui/StatusBadge';
import {
  executeControlledRelease,
  fetchApprovalArtifact,
  fetchApprovalAudit,
  fetchApprovalDetail,
  fetchApprovalReadiness,
  revokeApprovalRequest,
  submitApprovalDecision,
  verifyApprovalAudit,
} from '@/lib/api/approvals';
import { useAuth } from '@/lib/auth/AuthContext';
import { formatTimestamp, truncateDigest } from '@/lib/format';
import { DecisionSchema, type DecisionOutcome, type ReleaseExecutionRecord } from '@/types/api';

type DetailTab = 'overview' | 'diff' | 'readiness' | 'release' | 'audit';

const TABS: Array<{ id: DetailTab; label: string }> = [
  { id: 'overview', label: 'Overview & Policy' },
  { id: 'diff', label: 'Artifact Diff' },
  { id: 'readiness', label: '13-Point Readiness' },
  { id: 'release', label: 'Decision & Release' },
  { id: 'audit', label: 'Audit & Integrity' },
];

export function ApprovalDetailPage() {
  const { approvalId = '' } = useParams();
  const { session, hasRepositoryPermission } = useAuth();
  const queryClient = useQueryClient();

  const [activeTab, setActiveTab] = useState<DetailTab>('overview');
  const [decisionOutcome, setDecisionOutcome] = useState<DecisionOutcome>('approved');
  const [decisionComments, setDecisionComments] = useState('');
  const [confirmedHash, setConfirmedHash] = useState('');
  const [decisionFormErrors, setDecisionFormErrors] = useState<Record<string, string>>({});

  const [revokeDialogOpen, setRevokeDialogOpen] = useState(false);
  const [revokeReason, setRevokeReason] = useState('');
  const [revokeError, setRevokeError] = useState<string | null>(null);

  const [dryRun, setDryRun] = useState(true);
  const [commitMessage, setCommitMessage] = useState('');
  const [customBranchName, setCustomBranchName] = useState('');
  const [lastReleaseResult, setLastReleaseResult] = useState<ReleaseExecutionRecord | null>(null);

  const outcomeSelectId = useId();
  const hashInputId = useId();
  const commentsInputId = useId();
  const dryRunCheckboxId = useId();
  const commitMsgInputId = useId();
  const customBranchInputId = useId();
  const revokeReasonId = useId();

  const detailQuery = useQuery({
    queryKey: ['approvals', approvalId, 'detail'],
    queryFn: () => fetchApprovalDetail(approvalId),
    enabled: Boolean(approvalId),
  });

  const artifactQuery = useQuery({
    queryKey: ['approvals', approvalId, 'artifact'],
    queryFn: () => fetchApprovalArtifact(approvalId),
    enabled: Boolean(approvalId) && (activeTab === 'diff' || activeTab === 'release'),
  });

  const readinessQuery = useQuery({
    queryKey: ['approvals', approvalId, 'readiness'],
    queryFn: () => fetchApprovalReadiness(approvalId),
    enabled: Boolean(approvalId),
  });

  const auditQuery = useQuery({
    queryKey: ['approvals', approvalId, 'audit'],
    queryFn: () => fetchApprovalAudit(approvalId),
    enabled: Boolean(approvalId) && activeTab === 'audit',
  });

  const verifyAuditQuery = useQuery({
    queryKey: ['approvals', approvalId, 'audit', 'verify'],
    queryFn: () => verifyApprovalAudit(approvalId),
    enabled: false,
  });

  const decideMutation = useMutation({
    mutationFn: (payload: Parameters<typeof submitApprovalDecision>[1]) =>
      submitApprovalDecision(approvalId, payload),
    onSuccess: () => {
      setDecisionComments('');
      setDecisionFormErrors({});
      void queryClient.invalidateQueries({ queryKey: ['approvals', approvalId] });
      void queryClient.invalidateQueries({ queryKey: ['approvals', 'list'] });
      void queryClient.invalidateQueries({ queryKey: ['dashboard', 'summary'] });
    },
  });

  const revokeMutation = useMutation({
    mutationFn: (reason: string) => revokeApprovalRequest(approvalId, reason),
    onSuccess: () => {
      setRevokeDialogOpen(false);
      setRevokeReason('');
      setRevokeError(null);
      void queryClient.invalidateQueries({ queryKey: ['approvals', approvalId] });
      void queryClient.invalidateQueries({ queryKey: ['approvals', 'list'] });
      void queryClient.invalidateQueries({ queryKey: ['dashboard', 'summary'] });
    },
  });

  const releaseMutation = useMutation({
    mutationFn: (payload: Parameters<typeof executeControlledRelease>[1]) =>
      executeControlledRelease(approvalId, payload),
    onSuccess: (record) => {
      setLastReleaseResult(record);
      void queryClient.invalidateQueries({ queryKey: ['approvals', approvalId] });
      void queryClient.invalidateQueries({ queryKey: ['approvals', 'releases'] });
    },
  });

  function handleTabKeyDown(e: KeyboardEvent<HTMLButtonElement>, index: number) {
    if (e.key === 'ArrowRight') {
      const next = TABS[(index + 1) % TABS.length];
      if (next) setActiveTab(next.id);
    } else if (e.key === 'ArrowLeft') {
      const prev = TABS[(index - 1 + TABS.length) % TABS.length];
      if (prev) setActiveTab(prev.id);
    }
  }

  if (detailQuery.isPending) {
    return <LoadingSkeleton lines={6} label="Loading approval details" />;
  }

  if (detailQuery.isError || !detailQuery.data) {
    return (
      <div className="space-y-4">
        <Link
          to="/approvals"
          className="inline-flex items-center gap-1 text-sm font-medium text-indigo-600 hover:underline dark:text-indigo-400"
        >
          <ArrowLeft className="h-4 w-4" aria-hidden="true" />
          Back to Approvals
        </Link>
        <ErrorState
          title="Could not load approval request"
          error={detailQuery.error}
          onRetry={() => void detailQuery.refetch()}
        />
      </div>
    );
  }

  const req = detailQuery.data;
  const readiness = readinessQuery.data;
  const effectiveHash =
    confirmedHash || artifactQuery.data?.patch_sha256 || req.artifact_binding.patch_hash;
  const canApprove =
    hasRepositoryPermission(req.repository_id, 'approve') ||
    hasRepositoryPermission(req.repository_id, 'triage');
  const canRelease = hasRepositoryPermission(req.repository_id, 'release');
  const enforceSoD =
    req.approval_policy.separation_of_duties !== false && !req.approval_policy.allow_self_approval;
  const isSelfRequester = Boolean(session && req.requested_by === session.actor_id);
  const blockedBySoD = enforceSoD && isSelfRequester;

  function handleDecisionSubmit(e: FormEvent) {
    e.preventDefault();
    const candidateHash = decisionOutcome === 'approved' ? effectiveHash : undefined;
    const parsed = DecisionSchema.safeParse({
      outcome: decisionOutcome,
      comments: decisionComments,
      current_patch_hash: candidateHash,
    });
    if (!parsed.success) {
      const errs: Record<string, string> = {};
      for (const issue of parsed.error.issues) {
        const key = String(issue.path[0] ?? 'form');
        errs[key] = issue.message;
      }
      setDecisionFormErrors(errs);
      return;
    }
    setDecisionFormErrors({});
    decideMutation.mutate({
      outcome: parsed.data.outcome,
      comments: parsed.data.comments,
      current_patch_hash: parsed.data.current_patch_hash,
      associated_artifact_id: req.artifact_binding.artifact_id ?? undefined,
      associated_artifact_version: req.artifact_binding.artifact_version,
    });
  }

  function handleReleaseSubmit(e: FormEvent) {
    e.preventDefault();
    releaseMutation.mutate({
      dry_run: dryRun,
      commit_message: commitMessage.trim() || undefined,
      custom_branch_name: customBranchName.trim() || undefined,
    });
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <Link
            to="/approvals"
            className="inline-flex items-center gap-1 text-xs font-medium text-indigo-600 hover:underline dark:text-indigo-400"
          >
            <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
            Approvals Queue
          </Link>
          <h1 className="mt-1 text-2xl font-bold tracking-tight text-slate-900 dark:text-white">
            Candidate {req.release_candidate_id}
          </h1>
          <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-slate-500 dark:text-slate-400">
            <span className="font-mono">{req.approval_id}</span>
            <span>•</span>
            <span className="font-mono">{req.repository_id}</span>
            <span>•</span>
            <span>Branch: {req.artifact_binding.target_branch}</span>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <StatusBadge status={req.risk_level} />
          <StatusBadge status={req.status} />
          <span className="rounded-full border border-emerald-200 bg-emerald-50 px-2.5 py-0.5 text-xs font-medium text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/50 dark:text-emerald-300">
            Auto-merge: Disabled
          </span>
        </div>
      </div>

      <div
        role="tablist"
        aria-label="Approval inspection views"
        className="flex flex-wrap gap-1 border-b border-slate-200 dark:border-slate-800"
      >
        {TABS.map((tab, index) => {
          const isSelected = activeTab === tab.id;
          return (
            <button
              key={tab.id}
              type="button"
              role="tab"
              id={`tab-${tab.id}`}
              aria-selected={isSelected}
              aria-controls={`panel-${tab.id}`}
              onClick={() => setActiveTab(tab.id)}
              onKeyDown={(e) => handleTabKeyDown(e, index)}
              className={`border-b-2 px-4 py-2.5 text-sm font-medium transition-colors ${
                isSelected
                  ? 'border-indigo-600 text-indigo-600 dark:border-indigo-400 dark:text-indigo-400'
                  : 'border-transparent text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'
              }`}
            >
              {tab.label}
            </button>
          );
        })}
      </div>

      {activeTab === 'overview' ? (
        <section
          role="tabpanel"
          id="panel-overview"
          aria-labelledby="tab-overview"
          className="grid gap-6 lg:grid-cols-2"
        >
          <div className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
            <h2 className="text-base font-semibold text-slate-900 dark:text-white">
              Cryptographic Binding Metadata
            </h2>
            <dl className="mt-4 grid grid-cols-1 gap-3 text-xs sm:grid-cols-2">
              <div>
                <dt className="text-slate-500 dark:text-slate-400">Requested By</dt>
                <dd className="mt-1 font-mono text-slate-900 dark:text-white">
                  {req.requested_by}
                </dd>
              </div>
              <div>
                <dt className="text-slate-500 dark:text-slate-400">Target Branch</dt>
                <dd className="mt-1 font-mono text-slate-900 dark:text-white">
                  {req.artifact_binding.target_branch}
                </dd>
              </div>
              <div className="sm:col-span-2">
                <dt className="text-slate-500 dark:text-slate-400">Approved Patch SHA-256</dt>
                <dd className="mt-1 break-all font-mono text-slate-900 dark:text-white">
                  {req.artifact_binding.patch_hash}
                </dd>
              </div>
              <div>
                <dt className="text-slate-500 dark:text-slate-400">Artifact ID / Version</dt>
                <dd className="mt-1 font-mono text-slate-900 dark:text-white">
                  {req.artifact_binding.artifact_id ?? '—'} (v
                  {req.artifact_binding.artifact_version})
                </dd>
              </div>
              <div>
                <dt className="text-slate-500 dark:text-slate-400">Separation of Duties</dt>
                <dd className="mt-1 font-medium text-slate-900 dark:text-white">
                  {enforceSoD ? 'Enforced (requester cannot approve)' : 'Policy custom'}
                </dd>
              </div>
            </dl>

            <div className="mt-5 flex flex-wrap gap-2">
              <button
                type="button"
                onClick={() => setActiveTab('diff')}
                className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200"
              >
                <FileDiff className="h-3.5 w-3.5" aria-hidden="true" />
                Inspect Vault Diff
              </button>
              <button
                type="button"
                onClick={() => setActiveTab('release')}
                className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-indigo-700"
              >
                <ShieldCheck className="h-3.5 w-3.5" aria-hidden="true" />
                Review / Release Actions
              </button>
            </div>
          </div>

          <div className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
            <h2 className="text-base font-semibold text-slate-900 dark:text-white">
              Recorded Decisions ({req.decisions.length})
            </h2>
            {req.blocking_reasons.length > 0 ? (
              <div className="mt-3 rounded-lg border border-amber-200 bg-amber-50 p-3 text-xs text-amber-900 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-200">
                <div className="font-semibold">Blocking Reasons:</div>
                <ul className="mt-1 list-disc space-y-0.5 pl-4">
                  {req.blocking_reasons.map((reason, idx) => (
                    <li key={idx}>{reason}</li>
                  ))}
                </ul>
              </div>
            ) : null}

            {req.decisions.length === 0 ? (
              <p className="mt-4 text-sm text-slate-500 dark:text-slate-400">
                No reviewer decisions recorded yet.
              </p>
            ) : (
              <ul className="mt-4 space-y-3">
                {req.decisions.map((dec, idx) => (
                  <li
                    key={dec.decision_id ?? idx}
                    className="rounded-lg border border-slate-100 bg-slate-50 p-3 text-xs dark:border-slate-800 dark:bg-slate-800/50"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="font-mono font-semibold text-slate-900 dark:text-white">
                        {dec.actor_id} ({dec.actor_role})
                      </span>
                      <StatusBadge status={dec.outcome} />
                    </div>
                    {dec.reason ? (
                      <p className="mt-1.5 text-slate-700 dark:text-slate-300">{dec.reason}</p>
                    ) : null}
                  </li>
                ))}
              </ul>
            )}
          </div>
        </section>
      ) : null}

      {activeTab === 'diff' ? (
        <section role="tabpanel" id="panel-diff" aria-labelledby="tab-diff">
          {artifactQuery.isPending ? (
            <LoadingSkeleton lines={8} label="Loading sealed patch artifact from vault" />
          ) : artifactQuery.isError ? (
            <ErrorState
              title="Unable to retrieve sealed patch artifact"
              error={artifactQuery.error}
              onRetry={() => void artifactQuery.refetch()}
            />
          ) : artifactQuery.data ? (
            <DiffViewer
              patchContent={artifactQuery.data.patch_content}
              patchSha256={artifactQuery.data.patch_sha256}
              authorizedFiles={artifactQuery.data.authorized_files}
            />
          ) : null}
        </section>
      ) : null}

      {activeTab === 'readiness' ? (
        <section
          role="tabpanel"
          id="panel-readiness"
          aria-labelledby="tab-readiness"
          className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900"
        >
          {readinessQuery.isPending ? (
            <LoadingSkeleton lines={6} label="Evaluating 13-point release readiness" />
          ) : readinessQuery.isError ? (
            <ErrorState
              title="Readiness check failed"
              error={readinessQuery.error}
              onRetry={() => void readinessQuery.refetch()}
            />
          ) : readiness ? (
            <div className="space-y-4">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div>
                  <h2
                    id="readiness-checks-heading"
                    className="text-base font-semibold text-slate-900 dark:text-white"
                  >
                    13-Point Release Readiness Evaluation
                  </h2>
                  <p className="text-xs text-slate-500 dark:text-slate-400">
                    {readiness.passed_checks.length} passed • {readiness.failed_checks.length}{' '}
                    failed • Approvals {readiness.obtained_approvals}/{readiness.required_approvals}
                  </p>
                </div>
                <StatusBadge
                  status={readiness.is_release_ready ? 'ready' : readiness.status}
                  tone={readiness.is_release_ready ? 'success' : 'warning'}
                />
              </div>

              <div
                className="table-scroll-region"
                role="region"
                aria-labelledby="readiness-checks-heading"
                tabIndex={0}
              >
                <table className="w-full min-w-[40rem] text-left text-sm">
                  <thead className="border-b border-slate-200 text-xs uppercase text-slate-500 dark:border-slate-800 dark:text-slate-400">
                    <tr>
                      <th scope="col" className="py-2 pr-3 font-semibold">
                        Check
                      </th>
                      <th scope="col" className="px-3 py-2 font-semibold">
                        Outcome
                      </th>
                      <th scope="col" className="px-3 py-2 font-semibold">
                        Severity
                      </th>
                      <th scope="col" className="pl-3 py-2 font-semibold">
                        Details
                      </th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                    {readiness.checks_performed.map((chk) => (
                      <tr key={chk.check_name}>
                        <td className="py-2.5 pr-3 font-mono text-xs font-medium text-slate-900 dark:text-white">
                          {chk.check_name}
                        </td>
                        <td className="px-3 py-2.5">
                          <span className="inline-flex items-center gap-1 text-xs font-medium">
                            {chk.passed ? (
                              <>
                                <CheckCircle2
                                  className="h-4 w-4 text-emerald-600"
                                  aria-hidden="true"
                                />
                                <span className="text-emerald-700 dark:text-emerald-300">Pass</span>
                              </>
                            ) : (
                              <>
                                <XCircle className="h-4 w-4 text-rose-600" aria-hidden="true" />
                                <span className="text-rose-700 dark:text-rose-300">Fail</span>
                              </>
                            )}
                          </span>
                        </td>
                        <td className="px-3 py-2.5">
                          <StatusBadge status={chk.severity} />
                        </td>
                        <td className="pl-3 py-2.5 text-xs text-slate-600 dark:text-slate-300">
                          {chk.details}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          ) : null}
        </section>
      ) : null}

      {activeTab === 'release' ? (
        <section
          role="tabpanel"
          id="panel-release"
          aria-labelledby="tab-release"
          className="grid gap-6 lg:grid-cols-2"
        >
          <div className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
            <div className="flex items-center justify-between">
              <h2 className="text-base font-semibold text-slate-900 dark:text-white">
                Human Approval Decision
              </h2>
              <button
                type="button"
                onClick={() => setRevokeDialogOpen(true)}
                className="rounded-lg border border-rose-300 px-2.5 py-1 text-xs font-medium text-rose-700 hover:bg-rose-50 dark:border-rose-800 dark:text-rose-300 dark:hover:bg-rose-950/40"
              >
                Revoke Request
              </button>
            </div>

            {blockedBySoD ? (
              <div
                role="status"
                className="mt-4 flex items-start gap-2 rounded-lg border border-amber-200 bg-amber-50 p-3 text-xs text-amber-900 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-200"
              >
                <Lock className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
                <span>
                  Separation of Duties enforced: you submitted this request ({req.requested_by}), so
                  a different authorized reviewer must approve it.
                </span>
              </div>
            ) : !canApprove ? (
              <div
                role="status"
                className="mt-4 rounded-lg border border-slate-200 bg-slate-50 p-3 text-xs text-slate-700 dark:border-slate-800 dark:bg-slate-800/50 dark:text-slate-300"
              >
                You lack <code className="font-mono">APPROVE</code> or{' '}
                <code className="font-mono">TRIAGE</code> ACL on{' '}
                <code className="font-mono">{req.repository_id}</code>.
              </div>
            ) : (
              <form onSubmit={handleDecisionSubmit} noValidate className="mt-4 space-y-4">
                <div>
                  <label
                    htmlFor={outcomeSelectId}
                    className="block text-xs font-medium text-slate-700 dark:text-slate-300"
                  >
                    Decision Outcome
                  </label>
                  <select
                    id={outcomeSelectId}
                    value={decisionOutcome}
                    onChange={(e) => {
                      setDecisionOutcome(e.target.value as DecisionOutcome);
                      setDecisionFormErrors({});
                    }}
                    className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                  >
                    <option value="approved">Approve Exact Patch</option>
                    <option value="changes_requested">Request Changes</option>
                    <option value="rejected">Reject Candidate</option>
                  </select>
                </div>

                {decisionOutcome === 'approved' ? (
                  <div>
                    <label
                      htmlFor={hashInputId}
                      className="block text-xs font-medium text-slate-700 dark:text-slate-300"
                    >
                      Confirmed Patch SHA-256 Digest
                    </label>
                    <input
                      id={hashInputId}
                      type="text"
                      value={effectiveHash}
                      onChange={(e) => {
                        setConfirmedHash(e.target.value);
                        setDecisionFormErrors((prev) => ({ ...prev, current_patch_hash: '' }));
                      }}
                      aria-invalid={Boolean(decisionFormErrors.current_patch_hash)}
                      className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                    />
                    {decisionFormErrors.current_patch_hash ? (
                      <p className="mt-1 text-xs text-rose-600">
                        {decisionFormErrors.current_patch_hash}
                      </p>
                    ) : null}
                  </div>
                ) : null}

                <div>
                  <label
                    htmlFor={commentsInputId}
                    className="block text-xs font-medium text-slate-700 dark:text-slate-300"
                  >
                    Reviewer Rationale {decisionOutcome !== 'approved' ? '*' : ''}
                  </label>
                  <textarea
                    id={commentsInputId}
                    rows={3}
                    value={decisionComments}
                    onChange={(e) => {
                      setDecisionComments(e.target.value);
                      setDecisionFormErrors((prev) => ({ ...prev, comments: '' }));
                    }}
                    aria-invalid={Boolean(decisionFormErrors.comments)}
                    placeholder="Document your review verification and rationale…"
                    className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                  />
                  {decisionFormErrors.comments ? (
                    <p className="mt-1 text-xs text-rose-600">{decisionFormErrors.comments}</p>
                  ) : null}
                </div>

                {decideMutation.isError ? (
                  <ErrorState error={decideMutation.error} title="Decision rejected" />
                ) : null}

                <button
                  type="submit"
                  disabled={decideMutation.isPending}
                  className="rounded-lg bg-indigo-600 px-4 py-2 text-sm font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
                >
                  {decideMutation.isPending ? 'Recording Decision…' : 'Submit Decision'}
                </button>
              </form>
            )}
          </div>

          <div className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
            <h2 className="flex items-center gap-2 text-base font-semibold text-slate-900 dark:text-white">
              <Rocket className="h-4 w-4 text-indigo-600 dark:text-indigo-400" aria-hidden="true" />
              Controlled Release Execution
            </h2>

            <div className="mt-3 rounded-lg border border-indigo-200 bg-indigo-50/70 p-3 text-xs text-indigo-900 dark:border-indigo-900/60 dark:bg-indigo-950/30 dark:text-indigo-200">
              Auto-merge is strictly disabled (
              <code className="font-mono">AUTO_MERGE_ALLOWED=false</code>
              ). Controlled release creates a remote branch and Pull Request only after
              cryptographic patch verification.
            </div>

            {!canRelease ? (
              <p className="mt-4 text-xs text-slate-600 dark:text-slate-400">
                Requires <code className="font-mono">RELEASE</code> ACL permission on{' '}
                <code className="font-mono">{req.repository_id}</code>.
              </p>
            ) : (
              <form onSubmit={handleReleaseSubmit} className="mt-4 space-y-4">
                <div className="flex items-center gap-2">
                  <input
                    id={dryRunCheckboxId}
                    type="checkbox"
                    checked={dryRun}
                    onChange={(e) => setDryRun(e.target.checked)}
                    className="h-4 w-4 rounded border-slate-300 text-indigo-600"
                  />
                  <label
                    htmlFor={dryRunCheckboxId}
                    className="text-sm font-medium text-slate-800 dark:text-slate-200"
                  >
                    Dry-run mode (validates exact patch &amp; readiness without creating PR)
                  </label>
                </div>

                <div>
                  <label
                    htmlFor={customBranchInputId}
                    className="block text-xs font-medium text-slate-700 dark:text-slate-300"
                  >
                    Custom Release Branch Name (optional)
                  </label>
                  <input
                    id={customBranchInputId}
                    type="text"
                    value={customBranchName}
                    onChange={(e) => setCustomBranchName(e.target.value)}
                    placeholder={`agentforge/${req.release_candidate_id}`}
                    className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                  />
                </div>

                <div>
                  <label
                    htmlFor={commitMsgInputId}
                    className="block text-xs font-medium text-slate-700 dark:text-slate-300"
                  >
                    Commit Message Override (optional)
                  </label>
                  <input
                    id={commitMsgInputId}
                    type="text"
                    value={commitMessage}
                    onChange={(e) => setCommitMessage(e.target.value)}
                    placeholder="chore: apply human-approved patch"
                    className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                  />
                </div>

                {req.status !== 'approved' || (readiness && !readiness.is_release_ready) ? (
                  <div className="flex items-start gap-2 rounded-lg border border-amber-200 bg-amber-50 p-3 text-xs text-amber-900 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-200">
                    <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
                    <span>
                      Release requires <code className="font-mono">approved</code> status and
                      passing 13-point readiness.
                    </span>
                  </div>
                ) : null}

                {releaseMutation.isError ? (
                  <ErrorState error={releaseMutation.error} title="Release execution rejected" />
                ) : null}

                <button
                  type="submit"
                  disabled={releaseMutation.isPending}
                  className="rounded-lg bg-slate-900 px-4 py-2 text-sm font-semibold text-white hover:bg-slate-800 disabled:opacity-50 dark:bg-slate-100 dark:text-slate-900 dark:hover:bg-white"
                >
                  {releaseMutation.isPending
                    ? 'Executing…'
                    : dryRun
                      ? 'Execute Dry-Run Validation'
                      : 'Create Controlled PR Release'}
                </button>
              </form>
            )}

            {lastReleaseResult ? (
              <div className="mt-4 rounded-lg border border-emerald-200 bg-emerald-50 p-3 text-xs dark:border-emerald-800 dark:bg-emerald-950/40">
                <div className="font-semibold text-emerald-900 dark:text-emerald-200">
                  Release Recorded: {lastReleaseResult.release_id} ({lastReleaseResult.status})
                </div>
                <div className="mt-1 font-mono text-emerald-800 dark:text-emerald-300">
                  Branch: {lastReleaseResult.release_branch || '—'} • Auto-merged:{' '}
                  {String(Boolean(lastReleaseResult.pull_request?.is_merged))}
                </div>
                {lastReleaseResult.pull_request?.pr_url &&
                /^https?:\/\//i.test(lastReleaseResult.pull_request.pr_url) ? (
                  <a
                    href={lastReleaseResult.pull_request.pr_url}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="mt-1 inline-flex items-center gap-1 font-semibold text-indigo-700 hover:underline dark:text-indigo-300"
                  >
                    Open PR #{lastReleaseResult.pull_request.pr_number}{' '}
                    <ExternalLink className="h-3 w-3" aria-hidden="true" />
                  </a>
                ) : null}
              </div>
            ) : null}
          </div>
        </section>
      ) : null}

      {activeTab === 'audit' ? (
        <section
          role="tabpanel"
          id="panel-audit"
          aria-labelledby="tab-audit"
          className="space-y-4 rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900"
        >
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <h2 className="text-base font-semibold text-slate-900 dark:text-white">
                Tamper-Evident Audit Hash Chain
              </h2>
              <p className="text-xs text-slate-500 dark:text-slate-400">
                Every state transition is linked by SHA-256 hash chaining in the governance store.
              </p>
            </div>
            <button
              type="button"
              onClick={() => void verifyAuditQuery.refetch()}
              disabled={verifyAuditQuery.isFetching}
              className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
            >
              <ShieldCheck className="h-3.5 w-3.5" aria-hidden="true" />
              {verifyAuditQuery.isFetching ? 'Verifying…' : 'Verify Chain Integrity'}
            </button>
          </div>

          {verifyAuditQuery.data ? (
            <div
              role="status"
              className={`rounded-lg border p-3 text-xs ${
                verifyAuditQuery.data.is_valid
                  ? 'border-emerald-200 bg-emerald-50 text-emerald-900 dark:border-emerald-800 dark:bg-emerald-950/40 dark:text-emerald-200'
                  : 'border-rose-200 bg-rose-50 text-rose-900 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-200'
              }`}
            >
              Chain verification:{' '}
              <strong>{verifyAuditQuery.data.is_valid ? 'VALID' : 'VIOLATIONS DETECTED'}</strong> (
              {verifyAuditQuery.data.total_events} event(s) checked)
            </div>
          ) : null}

          {auditQuery.isPending ? (
            <LoadingSkeleton lines={4} label="Loading audit log" />
          ) : auditQuery.isError ? (
            <ErrorState error={auditQuery.error} />
          ) : (
            <ul className="space-y-2">
              {(auditQuery.data ?? []).map((ev) => (
                <li
                  key={ev.event_id}
                  className="rounded-lg border border-slate-100 bg-slate-50 p-3 text-xs dark:border-slate-800 dark:bg-slate-800/50"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="font-mono font-semibold text-slate-900 dark:text-white">
                      #{ev.sequence} {ev.action}
                    </span>
                    <span className="text-slate-500 dark:text-slate-400">
                      {formatTimestamp(ev.timestamp)}
                    </span>
                  </div>
                  {ev.reason ? (
                    <p className="mt-1 text-slate-700 dark:text-slate-300">{ev.reason}</p>
                  ) : null}
                  <div className="mt-1 font-mono text-[11px] text-slate-600 dark:text-slate-300">
                    Actor: {ev.actor_id} • Hash: {truncateDigest(ev.event_hash)}
                  </div>
                </li>
              ))}
            </ul>
          )}
        </section>
      ) : null}

      <ConfirmDialog
        open={revokeDialogOpen}
        title="Revoke Approval Request"
        description="Revoking marks this release candidate invalid and prevents release execution."
        confirmLabel="Revoke Approval Request"
        destructive
        isSubmitting={revokeMutation.isPending}
        onConfirm={() => {
          if (revokeReason.trim().length < 3) {
            setRevokeError('Provide a clear revocation reason (at least 3 characters).');
            return;
          }
          setRevokeError(null);
          revokeMutation.mutate(revokeReason.trim());
        }}
        onCancel={() => {
          setRevokeDialogOpen(false);
          setRevokeError(null);
        }}
      >
        <label
          htmlFor={revokeReasonId}
          className="block text-xs font-medium text-slate-700 dark:text-slate-300"
        >
          Revocation Audit Reason *
        </label>
        <input
          id={revokeReasonId}
          type="text"
          value={revokeReason}
          onChange={(e) => {
            setRevokeReason(e.target.value);
            if (revokeError) setRevokeError(null);
          }}
          aria-invalid={Boolean(revokeError)}
          placeholder="e.g. Superseded by updated patch"
          className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
        />
        {revokeError ? <p className="mt-1 text-xs text-rose-600">{revokeError}</p> : null}
      </ConfirmDialog>
    </div>
  );
}
