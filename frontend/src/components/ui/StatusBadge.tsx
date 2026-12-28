type Tone = 'neutral' | 'info' | 'success' | 'warning' | 'danger';

const STATUS_TONE_MAP: Record<string, Tone> = {
  approved: 'success',
  completed: 'success',
  passed: 'success',
  valid: 'success',
  ready: 'success',
  true: 'success',
  pending: 'warning',
  waiting_for_approval: 'warning',
  changes_requested: 'warning',
  paused: 'warning',
  medium: 'warning',
  blocked: 'danger',
  rejected: 'danger',
  revoked: 'danger',
  failed: 'danger',
  expired: 'danger',
  cancelled: 'neutral',
  high: 'danger',
  critical: 'danger',
  low: 'info',
  active: 'info',
  planning: 'info',
  analyzing: 'info',
  generating: 'info',
  verifying: 'info',
  repairing: 'info',
  reviewing: 'info',
};

const TONE_CLASSES: Record<Tone, string> = {
  neutral:
    'border-slate-300 bg-slate-100 text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300',
  info: 'border-indigo-200 bg-indigo-50 text-indigo-700 dark:border-indigo-800 dark:bg-indigo-950/60 dark:text-indigo-300',
  success:
    'border-emerald-200 bg-emerald-50 text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-300',
  warning:
    'border-amber-200 bg-amber-50 text-amber-800 dark:border-amber-800 dark:bg-amber-950/60 dark:text-amber-300',
  danger:
    'border-rose-200 bg-rose-50 text-rose-700 dark:border-rose-800 dark:bg-rose-950/60 dark:text-rose-300',
};

interface StatusBadgeProps {
  status: string;
  tone?: Tone;
  className?: string;
}

export function StatusBadge({ status, tone, className = '' }: StatusBadgeProps) {
  const normalized = status.toLowerCase();
  const resolvedTone = tone ?? STATUS_TONE_MAP[normalized] ?? 'neutral';
  const label = status.replace(/_/g, ' ');

  return (
    <span
      className={`inline-flex items-center rounded-full border px-2.5 py-0.5 text-xs font-medium capitalize ${TONE_CLASSES[resolvedTone]} ${className}`}
    >
      {label}
    </span>
  );
}
