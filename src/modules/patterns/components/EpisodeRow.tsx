'use client';

import type { EpisodeInfo } from '@/lib/core/types';

export interface EpisodeRowProps {
  episode: EpisodeInfo;
  onFeedback?: (id: string, verdict: 'confirmed' | 'rejected') => void | Promise<void>;
  /** Only offered when the episode belongs to an unnamed pattern. */
  onName?: (episode: EpisodeInfo) => void;
  /** Name of the pattern this episode belongs to, when known. */
  patternName?: string | null;
  /** True when the linked pattern is still an unnamed candidate. */
  patternIsCandidate?: boolean;
  /** Disable the actions while the page is saving a correction. */
  busy?: boolean;
}

function formatTime(ms: number): string {
  return new Date(ms).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

function formatDate(ms: number): string {
  return new Date(ms).toLocaleDateString([], { month: 'short', day: 'numeric' });
}

function formatDuration(startMs: number, endMs: number): string {
  const minutes = Math.max(0, Math.round((endMs - startMs) / 60000));
  if (minutes < 1) return 'under a minute';
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  return rest ? `${hours}h ${rest}m` : `${hours}h`;
}

function signalEntries(signals: Record<string, unknown>): Array<[string, string]> {
  const entries: Array<[string, string]> = [];
  for (const [key, value] of Object.entries(signals)) {
    if (entries.length >= 4) break;
    if (value == null) continue;
    if (typeof value === 'object') {
      entries.push([key, Array.isArray(value) ? `${value.length} values` : '…']);
    } else {
      entries.push([key, String(value)]);
    }
  }
  return entries;
}

const STATUS_LABEL: Record<string, string> = {
  new: 'needs a check',
  confirmed: 'confirmed',
  rejected: 'rejected',
};

export function EpisodeRow({
  episode,
  onFeedback,
  onName,
  patternName,
  patternIsCandidate = false,
  busy = false,
}: EpisodeRowProps) {
  const signals = signalEntries(episode.signals);
  const canFeedback = episode.status === 'new' && episode.patternId != null && onFeedback;
  const canName = episode.patternId != null && !patternName && onName;

  return (
    <div
      className="flex flex-col sm:flex-row sm:items-center gap-3 py-3 border-b border-[var(--card-border)] last:border-0"
      data-testid={`episode-${episode.id}`}
    >
      <div className="min-w-0 flex-1 space-y-1">
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
          <time dateTime={new Date(episode.startMs).toISOString()} className="font-semibold text-[var(--foreground)]">
            {formatDate(episode.startMs)} · {formatTime(episode.startMs)}
          </time>
          <span className="text-[var(--muted)]">
            {formatDuration(episode.startMs, episode.endMs)}
          </span>
          <span className="inline-flex items-center rounded-full bg-black/5 dark:bg-white/10 px-2 py-0.5 font-medium text-[var(--muted)]">
            {episode.scope}
          </span>
          {episode.status !== 'new' && (
            <span className="inline-flex items-center rounded-full bg-potato-100 dark:bg-potato-950/60 px-2 py-0.5 font-medium text-potato-800 dark:text-potato-300">
              {STATUS_LABEL[episode.status] ?? episode.status}
            </span>
          )}
        </div>
        <p className="text-xs text-[var(--muted)] truncate">
          {patternName ? `${patternName} · ` : ''}
          {episode.kind}
          {signals.length > 0 && (
            <span className="ml-2">
              {signals.map(([key, value]) => `${key}: ${value}`).join(' · ')}
            </span>
          )}
        </p>
      </div>

      <div className="flex shrink-0 flex-wrap items-center gap-2">
        {canFeedback && (
          <>
            <span className="text-xs text-[var(--muted)]">Was this right?</span>
            <button
              type="button"
              className="btn-secondary text-xs px-3 py-1.5"
              disabled={busy}
              onClick={() => void onFeedback(episode.id, 'confirmed')}
            >
              Confirm
            </button>
            <button
              type="button"
              className="btn-ghost text-xs px-3 py-1.5"
              disabled={busy}
              onClick={() => void onFeedback(episode.id, 'rejected')}
            >
              Reject
            </button>
          </>
        )}
        {canName && (
          <button
            type="button"
            className="btn-ghost text-xs px-3 py-1.5 text-potato-700 dark:text-potato-300"
            onClick={() => onName(episode)}
          >
            {patternIsCandidate ? 'Name candidate' : 'Name this'}
          </button>
        )}
      </div>
    </div>
  );
}
