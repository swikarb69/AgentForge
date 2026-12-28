import type { ReactNode } from 'react';
import { AlertTriangle, RefreshCw, ShieldAlert, Inbox } from 'lucide-react';
import { ApiError } from '@/lib/api/client';

export function LoadingSkeleton({
  lines = 4,
  label = 'Loading content',
}: {
  lines?: number;
  label?: string;
}) {
  return (
    <div
      role="status"
      aria-live="polite"
      className="space-y-3 rounded-xl border border-slate-200 bg-white p-5 dark:border-slate-800 dark:bg-slate-900"
    >
      <span className="visually-hidden">{label}</span>
      <div className="h-5 w-1/3 animate-pulse rounded bg-slate-200 dark:bg-slate-800" />
      {Array.from({ length: lines }).map((_, idx) => (
        <div
          key={idx}
          className="h-4 animate-pulse rounded bg-slate-100 dark:bg-slate-800/80"
          style={{ width: `${88 - (idx % 3) * 14}%` }}
        />
      ))}
    </div>
  );
}

export function EmptyState({
  title,
  description,
  action,
}: {
  title: string;
  description: string;
  action?: ReactNode;
}) {
  return (
    <div className="flex flex-col items-center justify-center rounded-xl border border-dashed border-slate-300 bg-white px-6 py-10 text-center dark:border-slate-700 dark:bg-slate-900">
      <Inbox className="h-8 w-8 text-slate-400 dark:text-slate-500" aria-hidden="true" />
      <h3 className="mt-3 text-base font-semibold text-slate-900 dark:text-slate-100">{title}</h3>
      <p className="mt-1 max-w-md text-sm text-slate-600 dark:text-slate-400">{description}</p>
      {action ? <div className="mt-4">{action}</div> : null}
    </div>
  );
}

export function ErrorState({
  title,
  message,
  error,
  onRetry,
  action,
}: {
  title?: string;
  message?: string;
  error?: unknown;
  onRetry?: () => void;
  action?: ReactNode;
}) {
  const apiErr = error instanceof ApiError ? error : null;
  const resolvedTitle =
    title ??
    (apiErr?.isForbidden
      ? 'Access denied'
      : apiErr?.isNotFound
        ? 'Resource not found'
        : apiErr?.isUnauthorized
          ? 'Authentication required'
          : 'Request error');

  const resolvedMessage =
    message ??
    (apiErr
      ? apiErr.detail
      : error instanceof Error
        ? error.message
        : 'An unexpected error occurred while communicating with AgentForge.');

  const Icon = apiErr?.isForbidden || apiErr?.isUnauthorized ? ShieldAlert : AlertTriangle;

  return (
    <div
      role="alert"
      className="rounded-xl border border-rose-200 bg-rose-50/70 p-5 dark:border-rose-900/60 dark:bg-rose-950/30"
    >
      <div className="flex items-start gap-3">
        <Icon
          className="mt-0.5 h-5 w-5 shrink-0 text-rose-600 dark:text-rose-400"
          aria-hidden="true"
        />
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-sm font-semibold text-rose-900 dark:text-rose-200">
              {resolvedTitle}
            </h3>
            {apiErr && apiErr.status > 0 ? (
              <span className="rounded border border-rose-300 px-1.5 py-0.5 font-mono text-xs text-rose-800 dark:border-rose-800 dark:text-rose-300">
                HTTP {apiErr.status}
              </span>
            ) : null}
          </div>
          <p className="mt-1 text-sm text-rose-800 dark:text-rose-300">{resolvedMessage}</p>
          <div className="mt-3 flex flex-wrap gap-2">
            {onRetry ? (
              <button
                type="button"
                onClick={onRetry}
                className="inline-flex items-center gap-1.5 rounded-lg border border-rose-300 bg-white px-3 py-1.5 text-xs font-medium text-rose-800 hover:bg-rose-50 dark:border-rose-800 dark:bg-slate-900 dark:text-rose-200 dark:hover:bg-slate-800"
              >
                <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
                Retry
              </button>
            ) : null}
            {action}
          </div>
        </div>
      </div>
    </div>
  );
}
