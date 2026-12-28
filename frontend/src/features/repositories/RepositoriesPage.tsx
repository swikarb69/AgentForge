import { useId, useState } from 'react';
import type { FormEvent } from 'react';
import { useMutation, useQuery } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
import { FolderGit2, Search, Sparkles } from 'lucide-react';
import { EmptyState, ErrorState, LoadingSkeleton } from '@/components/ui/StateViews';
import { StatusBadge } from '@/components/ui/StatusBadge';
import {
  analyzeRepository,
  fetchAuthorizedRepositories,
  searchRepository,
} from '@/lib/api/repositories';

export function RepositoriesPage() {
  const [filterText, setFilterText] = useState('');
  const [analyzePath, setAnalyzePath] = useState('');
  const [analyzePathError, setAnalyzePathError] = useState<string | null>(null);
  const [searchRepoPath, setSearchRepoPath] = useState('');
  const [searchQueryText, setSearchQueryText] = useState('');
  const [searchFormError, setSearchFormError] = useState<string | null>(null);

  const filterInputId = useId();
  const analyzeInputId = useId();
  const analyzeErrorId = useId();
  const searchPathId = useId();
  const searchQueryId = useId();
  const searchErrorId = useId();

  const reposQuery = useQuery({
    queryKey: ['repositories', 'directory'],
    queryFn: () => fetchAuthorizedRepositories(),
  });

  const analyzeMutation = useMutation({
    mutationFn: (path: string) => analyzeRepository(path),
  });

  const searchMutation = useMutation({
    mutationFn: (payload: { repository_path: string; query: string }) =>
      searchRepository({ ...payload, limit: 15 }),
  });

  const allRepos = reposQuery.data?.repositories ?? [];
  const filteredRepos = allRepos.filter((repo) => {
    if (!filterText.trim()) return true;
    const needle = filterText.trim().toLowerCase();
    return (
      repo.repository_id.toLowerCase().includes(needle) ||
      repo.permissions.some((p) => p.toLowerCase().includes(needle))
    );
  });

  function validateAnalyzePath(value: string): string | null {
    if (!value.trim()) {
      return 'Provide a repository path or workspace identifier to analyze.';
    }
    return null;
  }

  function handleAnalyzeSubmit(e: FormEvent) {
    e.preventDefault();
    const err = validateAnalyzePath(analyzePath);
    if (err) {
      setAnalyzePathError(err);
      return;
    }
    setAnalyzePathError(null);
    analyzeMutation.mutate(analyzePath.trim());
  }

  function handleSearchSubmit(e: FormEvent) {
    e.preventDefault();
    if (!searchRepoPath.trim() || !searchQueryText.trim()) {
      setSearchFormError('Both repository path and search query are required.');
      return;
    }
    setSearchFormError(null);
    searchMutation.mutate({
      repository_path: searchRepoPath.trim(),
      query: searchQueryText.trim(),
    });
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-slate-900 dark:text-white">
            Repositories
          </h1>
          <p className="mt-1 text-sm text-slate-600 dark:text-slate-400">
            Repositories explicitly authorized for your identity and workspace inspection tools.
          </p>
        </div>

        <div className="w-full sm:w-72">
          <label htmlFor={filterInputId} className="visually-hidden">
            Filter authorized repositories
          </label>
          <div className="relative">
            <Search
              className="pointer-events-none absolute top-1/2 left-3 h-4 w-4 -translate-y-1/2 text-slate-400"
              aria-hidden="true"
            />
            <input
              id={filterInputId}
              type="search"
              value={filterText}
              onChange={(e) => setFilterText(e.target.value)}
              placeholder="Filter repositories or permissions…"
              className="w-full rounded-lg border border-slate-300 bg-white py-2 pr-3 pl-9 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
            />
          </div>
        </div>
      </div>

      {reposQuery.isPending ? (
        <LoadingSkeleton lines={5} label="Loading authorized repositories" />
      ) : reposQuery.isError ? (
        <ErrorState
          title="Failed to load repositories"
          error={reposQuery.error}
          onRetry={() => void reposQuery.refetch()}
        />
      ) : filteredRepos.length === 0 ? (
        <EmptyState
          title="No matching authorized repositories"
          description={
            allRepos.length === 0
              ? 'Your account does not currently hold repository ACL grants. Contact an administrator to grant access.'
              : 'Adjust your filter query to see matching repositories.'
          }
        />
      ) : (
        <section className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
          <div className="mb-3 flex items-center justify-between">
            <h2
              id="repo-table-heading"
              className="text-base font-semibold text-slate-900 dark:text-white"
            >
              Authorized Repository Directory ({filteredRepos.length})
            </h2>
            {reposQuery.data?.has_wildcard_access ? (
              <StatusBadge status="wildcard_acl" tone="info" />
            ) : null}
          </div>

          <div
            className="table-scroll-region"
            role="region"
            aria-labelledby="repo-table-heading"
            tabIndex={0}
          >
            <table className="w-full min-w-[40rem] text-left text-sm">
              <thead className="border-b border-slate-200 text-xs uppercase text-slate-500 dark:border-slate-800 dark:text-slate-400">
                <tr>
                  <th scope="col" className="py-2.5 pr-4 font-semibold">
                    Repository ID
                  </th>
                  <th scope="col" className="px-3 py-2.5 font-semibold">
                    Granted ACLs
                  </th>
                  <th scope="col" className="px-3 py-2.5 font-semibold">
                    Capabilities
                  </th>
                  <th scope="col" className="pl-3 py-2.5 font-semibold">
                    Actions
                  </th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                {filteredRepos.map((repo) => (
                  <tr key={repo.repository_id}>
                    <td className="py-3 pr-4 font-mono text-xs font-semibold text-slate-900 dark:text-white">
                      <span className="inline-flex items-center gap-1.5">
                        <FolderGit2
                          className="h-4 w-4 text-indigo-600 dark:text-indigo-400"
                          aria-hidden="true"
                        />
                        {repo.repository_id}
                      </span>
                    </td>
                    <td className="px-3 py-3">
                      <div className="flex flex-wrap gap-1">
                        {repo.permissions.map((perm) => (
                          <StatusBadge key={perm} status={perm} tone="info" />
                        ))}
                      </div>
                    </td>
                    <td className="px-3 py-3 text-xs text-slate-600 dark:text-slate-300">
                      {[
                        repo.can_read ? 'Read' : null,
                        repo.can_write ? 'Write' : null,
                        repo.can_review ? 'Review' : null,
                        repo.can_approve ? 'Approve' : null,
                        repo.can_release ? 'Release' : null,
                      ]
                        .filter(Boolean)
                        .join(' • ') || 'Restricted'}
                    </td>
                    <td className="pl-3 py-3">
                      <div className="flex flex-wrap gap-2">
                        <Link
                          to={`/approvals?repository_id=${encodeURIComponent(repo.repository_id)}`}
                          className="rounded border border-slate-300 px-2 py-1 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800"
                        >
                          Approvals
                        </Link>
                        {repo.can_write ? (
                          <Link
                            to={`/workflows?repository_id=${encodeURIComponent(repo.repository_id)}`}
                            className="rounded bg-indigo-600 px-2 py-1 text-xs font-medium text-white hover:bg-indigo-700"
                          >
                            Start Workflow
                          </Link>
                        ) : null}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}

      <div className="grid gap-6 lg:grid-cols-2">
        <section className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
          <h2 className="flex items-center gap-2 text-base font-semibold text-slate-900 dark:text-white">
            <Sparkles className="h-4 w-4 text-indigo-600 dark:text-indigo-400" aria-hidden="true" />
            Analyze Repository Structure
          </h2>
          <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
            Requires <code className="font-mono">WRITE</code> ACL on the resolved repository.
          </p>

          <form onSubmit={handleAnalyzeSubmit} noValidate className="mt-4 space-y-3">
            <div>
              <label
                htmlFor={analyzeInputId}
                className="block text-xs font-medium text-slate-700 dark:text-slate-300"
              >
                Workspace Repository Path
              </label>
              <input
                id={analyzeInputId}
                type="text"
                value={analyzePath}
                onChange={(e) => {
                  setAnalyzePath(e.target.value);
                  if (analyzePathError) setAnalyzePathError(null);
                }}
                onBlur={() => setAnalyzePathError(validateAnalyzePath(analyzePath))}
                aria-invalid={Boolean(analyzePathError)}
                aria-describedby={analyzePathError ? analyzeErrorId : undefined}
                placeholder="e.g. /workspace/acme-repo"
                className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
              />
              {analyzePathError ? (
                <p id={analyzeErrorId} className="mt-1 text-xs text-rose-600 dark:text-rose-400">
                  {analyzePathError}
                </p>
              ) : null}
            </div>

            <button
              type="submit"
              disabled={analyzeMutation.isPending}
              className="rounded-lg bg-indigo-600 px-3.5 py-2 text-sm font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
            >
              {analyzeMutation.isPending ? 'Analyzing…' : 'Run Analysis'}
            </button>
          </form>

          {analyzeMutation.isError ? (
            <div className="mt-4">
              <ErrorState error={analyzeMutation.error} title="Analysis rejected" />
            </div>
          ) : null}

          {analyzeMutation.data ? (
            <div className="mt-4 rounded-lg border border-slate-200 bg-slate-50 p-3 text-xs dark:border-slate-800 dark:bg-slate-800/50">
              <div className="font-semibold text-slate-900 dark:text-white">
                {analyzeMutation.data.repository_name}
              </div>
              <div className="mt-1 text-slate-600 dark:text-slate-300">
                Files: {analyzeMutation.data.total_files} ({analyzeMutation.data.total_source_files}{' '}
                source, {analyzeMutation.data.total_test_files} test) • Symbols:{' '}
                {analyzeMutation.data.symbols_count}
              </div>
            </div>
          ) : null}
        </section>

        <section className="rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900">
          <h2 className="flex items-center gap-2 text-base font-semibold text-slate-900 dark:text-white">
            <Search className="h-4 w-4 text-indigo-600 dark:text-indigo-400" aria-hidden="true" />
            Search Indexed Repository
          </h2>
          <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
            Requires <code className="font-mono">READ</code> ACL on the target repository.
          </p>

          <form onSubmit={handleSearchSubmit} noValidate className="mt-4 space-y-3">
            <div>
              <label
                htmlFor={searchPathId}
                className="block text-xs font-medium text-slate-700 dark:text-slate-300"
              >
                Repository Path
              </label>
              <input
                id={searchPathId}
                type="text"
                value={searchRepoPath}
                onChange={(e) => {
                  setSearchRepoPath(e.target.value);
                  if (searchFormError) setSearchFormError(null);
                }}
                aria-invalid={Boolean(searchFormError)}
                aria-describedby={searchFormError ? searchErrorId : undefined}
                placeholder="e.g. /workspace/acme-repo"
                className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
              />
            </div>
            <div>
              <label
                htmlFor={searchQueryId}
                className="block text-xs font-medium text-slate-700 dark:text-slate-300"
              >
                Symbol or Query
              </label>
              <input
                id={searchQueryId}
                type="text"
                value={searchQueryText}
                onChange={(e) => {
                  setSearchQueryText(e.target.value);
                  if (searchFormError) setSearchFormError(null);
                }}
                aria-invalid={Boolean(searchFormError)}
                aria-describedby={searchFormError ? searchErrorId : undefined}
                placeholder="e.g. verify_patch_hash"
                className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
              />
            </div>
            {searchFormError ? (
              <p id={searchErrorId} className="text-xs text-rose-600 dark:text-rose-400">
                {searchFormError}
              </p>
            ) : null}

            <button
              type="submit"
              disabled={searchMutation.isPending}
              className="rounded-lg bg-slate-900 px-3.5 py-2 text-sm font-semibold text-white hover:bg-slate-800 disabled:opacity-50 dark:bg-slate-100 dark:text-slate-900 dark:hover:bg-white"
            >
              {searchMutation.isPending ? 'Searching…' : 'Search Code'}
            </button>
          </form>

          {searchMutation.isError ? (
            <div className="mt-4">
              <ErrorState error={searchMutation.error} title="Search rejected" />
            </div>
          ) : null}

          {searchMutation.data ? (
            <div className="mt-4 space-y-2">
              <div className="text-xs font-semibold text-slate-700 dark:text-slate-300">
                {searchMutation.data.total_matches} match(es)
              </div>
              {searchMutation.data.results.slice(0, 5).map((match, idx) => (
                <div
                  key={`${match.chunk.file_path}:${match.chunk.start_line}:${idx}`}
                  className="rounded-lg border border-slate-200 bg-slate-50 p-2.5 text-xs dark:border-slate-800 dark:bg-slate-800/50"
                >
                  <div className="font-mono font-semibold text-indigo-700 dark:text-indigo-300">
                    {match.chunk.file_path}:{match.chunk.start_line}-{match.chunk.end_line}
                  </div>
                  <pre className="mt-1 overflow-x-auto font-mono text-[11px] text-slate-700 dark:text-slate-300">
                    {match.chunk.content.slice(0, 200)}
                  </pre>
                </div>
              ))}
            </div>
          ) : null}
        </section>
      </div>
    </div>
  );
}
