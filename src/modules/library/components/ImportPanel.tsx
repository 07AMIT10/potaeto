'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
import { importKindLabel } from '@/modules/library/lib/format';
import type { LibraryApi } from '@/modules/library/lib/api';
import type { ImportJob } from '@/modules/library/lib/types';

export interface ImportPanelProps {
  api: LibraryApi;
  /** Increment after queueing an import so the panel reloads immediately. */
  refreshKey?: number;
}

const ACTIVE_STATUSES = new Set(['queued', 'running', 'claimed']);

function statusClasses(status: string): string {
  switch (status) {
    case 'completed':
      return 'bg-emerald-500/10 text-emerald-700';
    case 'failed':
      return 'bg-red-500/10 text-red-700';
    case 'cancelled':
      return 'bg-slate-500/10 text-slate-600';
    case 'running':
    case 'claimed':
      return 'bg-sky-500/10 text-sky-700';
    default:
      return 'bg-amber-500/10 text-amber-700';
  }
}

function countsSummary(job: ImportJob): string {
  const parts: string[] = [];
  const imported = job.counts.imported ?? job.counts.works ?? job.counts.files;
  if (typeof imported === 'number') parts.push(`${imported} imported`);
  if (typeof job.counts.skipped === 'number') parts.push(`${job.counts.skipped} skipped`);
  if (typeof job.counts.failed === 'number') parts.push(`${job.counts.failed} failed`);
  return parts.join(' · ');
}

/** Import queue with live-ish polling while jobs are queued or running. */
export function ImportPanel({ api, refreshKey = 0 }: ImportPanelProps) {
  const [jobs, setJobs] = useState<ImportJob[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setError(null);
      setJobs(await api.listImports());
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load imports');
    } finally {
      setLoading(false);
    }
  }, [api]);

  useEffect(() => {
    void load();
  }, [load, refreshKey]);

  const hasActive = useMemo(
    () => jobs.some((job) => ACTIVE_STATUSES.has(job.status)),
    [jobs],
  );

  useEffect(() => {
    if (!hasActive) return;
    const timer = setInterval(() => {
      void load();
    }, 4000);
    return () => clearInterval(timer);
  }, [hasActive, load]);

  return (
    <section className="card overflow-hidden" aria-labelledby="imports-heading">
      <div className="flex items-center justify-between border-b border-[var(--card-border)] px-4 py-3 sm:px-5">
        <div>
          <h2 id="imports-heading" className="text-sm font-semibold text-[var(--foreground)]">
            Import activity
          </h2>
          <p className="text-[11px] text-[var(--muted)]">
            LibriVox downloads, folder scans, and uploads queued on your core.
          </p>
        </div>
        <button type="button" className="btn-secondary px-3 py-1.5 text-xs" onClick={() => void load()}>
          Refresh
        </button>
      </div>

      {loading && jobs.length === 0 ? (
        <p className="px-4 py-6 text-center text-xs text-[var(--muted)]" aria-busy="true">
          Loading import activity…
        </p>
      ) : error ? (
        <div className="px-4 py-6 text-center" role="alert">
          <p className="text-xs text-red-600">Could not load imports: {error}</p>
          <button type="button" className="btn-secondary mt-3 px-3 py-1.5 text-xs" onClick={() => void load()}>
            Try again
          </button>
        </div>
      ) : jobs.length === 0 ? (
        <p className="px-4 py-6 text-center text-xs text-[var(--muted)]">
          No imports yet. Search LibriVox, point the core at a folder, or upload a file above.
        </p>
      ) : (
        <ul className="divide-y divide-[var(--card-border)]">
          {jobs.map((job) => {
            const progress =
              typeof job.progress === 'number' ? Math.min(1, Math.max(0, job.progress)) : null;
            const counts = countsSummary(job);
            return (
              <li key={job.id} className="px-4 py-3 sm:px-5">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-xs font-semibold text-[var(--foreground)]">
                    {importKindLabel(job.kind)}
                  </span>
                  <span
                    className={`rounded-full px-2 py-0.5 text-[10px] font-semibold capitalize ${statusClasses(job.status)}`}
                  >
                    {job.status}
                  </span>
                  {job.stage && (
                    <span className="text-[11px] text-[var(--muted)]">{job.stage}</span>
                  )}
                  {job.attempts > 1 && (
                    <span className="text-[10px] text-[var(--muted)]">attempt {job.attempts}</span>
                  )}
                </div>

                {progress !== null && (
                  <div className="mt-2 h-1 overflow-hidden rounded-full bg-[var(--card-border)]">
                    <div className="h-full bg-potato-500" style={{ width: `${progress * 100}%` }} />
                  </div>
                )}

                <div className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[11px] text-[var(--muted)]">
                  {job.remoteId && <span className="truncate">id: {job.remoteId}</span>}
                  {counts && <span>{counts}</span>}
                  {job.updatedAt && <span>Updated {new Date(job.updatedAt).toLocaleString()}</span>}
                </div>

                {job.error && (
                  <p className="mt-1 break-words text-[11px] text-red-600" role="alert">
                    {job.error}
                  </p>
                )}
              </li>
            );
          })}
        </ul>
      )}
      {hasActive && (
        <p className="border-t border-[var(--card-border)] px-4 py-2 text-[11px] text-[var(--muted)] sm:px-5">
          Updates automatically while an import is running.
        </p>
      )}
    </section>
  );
}
