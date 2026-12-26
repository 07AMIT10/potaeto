'use client';

import type { SessionState, TranscriptStatus } from '@/modules/journal/lib/types';

/**
 * Entry state badges in the only honest vocabulary (spec §6.4).
 * `Server-verified` is the ONLY green claim — reserving emerald for it
 * keeps "received" from ever reading as "backed up". Transcript state is
 * a separate dot and is never conflated with video verification.
 */

export interface StateBadgeView {
  label: string;
  /** Tailwind classes for the badge pill. */
  className: string;
}

const NEUTRAL =
  'bg-slate-500/10 text-slate-600 dark:text-slate-300 border border-slate-500/30';
const AMBER =
  'bg-amber-500/10 text-amber-700 dark:text-amber-300 border border-amber-500/30';
const GREEN =
  'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/40';

/**
 * Map a client or raw server state string onto the §6.4 label. A deleted
 * entry shows the pending-purge state rather than pretending it is gone
 * from every copy (spec §5 step 4).
 */
export function stateBadgeView(
  state: SessionState | string,
  opts: { deletedAt?: string | null } = {},
): StateBadgeView {
  if (opts.deletedAt || state === 'deleted') {
    return { label: 'Deletion pending backup purge', className: AMBER };
  }
  switch (state) {
    case 'recording':
      return { label: 'Recording', className: 'bg-red-500/10 text-red-600 dark:text-red-300 border border-red-500/30' };
    case 'server_verified':
      return { label: 'Server-verified', className: GREEN };
    case 'offloaded':
      return { label: 'Offloaded', className: NEUTRAL };
    case 'syncing':
      return { label: 'Syncing…', className: AMBER };
    case 'on_device':
    case 'receiving':
    default:
      return { label: 'On-device', className: NEUTRAL };
  }
}

export function StateBadge({
  state,
  deletedAt,
}: {
  state: SessionState | string;
  deletedAt?: string | null;
}) {
  const view = stateBadgeView(state, { deletedAt });
  return (
    <span
      data-testid="state-badge"
      className={`inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium ${view.className}`}
    >
      {view.label}
    </span>
  );
}

const TRANSCRIPT_LABELS: Record<TranscriptStatus, string> = {
  pending: 'Transcript pending',
  done: 'Transcript done',
  failed: 'Transcript failed',
};

/** Separate transcript dot: pending/done/failed, never a video-state claim. */
export function TranscriptDot({ status }: { status: TranscriptStatus }) {
  const dotClass =
    status === 'done'
      ? 'bg-slate-400'
      : status === 'failed'
        ? 'bg-red-500'
        : 'bg-amber-500';
  return (
    <span
      data-testid="transcript-dot"
      className="inline-flex items-center gap-1.5 text-[11px] text-[var(--muted)]"
    >
      <span aria-hidden className={`h-1.5 w-1.5 rounded-full ${dotClass}`} />
      {TRANSCRIPT_LABELS[status]}
    </span>
  );
}
