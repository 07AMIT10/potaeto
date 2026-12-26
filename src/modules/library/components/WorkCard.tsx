'use client';

import Link from 'next/link';
import {
  formatDuration,
  formatProgressPercent,
  formatRemaining,
  progressFraction,
  sourceLabel,
} from '@/modules/library/lib/format';
import type { WorkProgress, WorkSummary } from '@/modules/library/lib/types';

export interface WorkCardProps {
  work: WorkSummary;
  progress?: WorkProgress | null;
}

function Cover({ work }: { work: WorkSummary }) {
  if (work.coverUrl) {
    return (
      // eslint-disable-next-line @next/next/no-img-element -- artwork can be any core/catalog URL
      <img
        src={work.coverUrl}
        alt=""
        className="h-full w-full object-cover"
        loading="lazy"
      />
    );
  }
  return (
    <div
      className="flex h-full w-full items-center justify-center bg-gradient-to-br from-potato-500/80 to-amber-700/70 text-3xl"
      aria-hidden
    >
      🎧
    </div>
  );
}

/** One book in the library grid or the continue-listening row. */
export function WorkCard({ work, progress }: WorkCardProps) {
  // Chapter files store a position relative to their own asset; add the
  // chapter offset so the card shows the place in the whole book.
  const position =
    (progress?.positionSeconds ?? 0) + (progress?.chapterStartSeconds ?? 0);
  const fraction = progressFraction(position, work.totalSeconds);
  const percent = formatProgressPercent(position, work.totalSeconds);
  const ready = work.status === 'ready' || work.status === 'published';

  return (
    <Link
      href={`/library/work?id=${encodeURIComponent(work.id)}`}
      className="card group flex gap-3 p-3 transition-transform hover:-translate-y-0.5 hover:shadow-md focus-visible:outline focus-visible:outline-2 focus-visible:outline-potato-500"
    >
      <div className="relative h-24 w-16 shrink-0 overflow-hidden rounded-xl bg-[var(--card-border)] sm:h-28 sm:w-20">
        <Cover work={work} />
        {fraction > 0 && (
          <div className="absolute inset-x-0 bottom-0 h-1 bg-black/40" aria-hidden>
            <div className="h-full bg-potato-400" style={{ width: `${fraction * 100}%` }} />
          </div>
        )}
      </div>

      <div className="flex min-w-0 flex-1 flex-col">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="rounded-full bg-potato-500/10 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-potato-600">
            {sourceLabel(work.source)}
          </span>
          {work.variants.hls && (
            <span className="rounded-full bg-emerald-500/10 px-2 py-0.5 text-[10px] font-semibold text-emerald-700">
              HLS
            </span>
          )}
          {work.variants.m4b && (
            <span className="rounded-full bg-sky-500/10 px-2 py-0.5 text-[10px] font-semibold text-sky-700">
              M4B
            </span>
          )}
          {!ready && (
            <span className="rounded-full bg-amber-500/10 px-2 py-0.5 text-[10px] font-semibold text-amber-700">
              {work.status.replace(/_/g, ' ')}
            </span>
          )}
        </div>

        <h3 className="mt-1 line-clamp-2 text-sm font-semibold leading-snug text-[var(--foreground)] group-hover:text-potato-600">
          {work.title}
        </h3>
        <p className="mt-0.5 truncate text-xs text-[var(--muted)]">
          {work.author || 'Unknown author'}
        </p>

        <div className="mt-auto flex flex-wrap items-center gap-x-2 gap-y-0.5 pt-2 text-[11px] text-[var(--muted)]">
          <span>{formatDuration(work.totalSeconds)}</span>
          {work.chapterCount > 0 && (
            <>
              <span aria-hidden>·</span>
              <span>
                {work.chapterCount} {work.chapterCount === 1 ? 'chapter' : 'chapters'}
              </span>
            </>
          )}
          {progress && position > 0 && (
            <>
              <span aria-hidden>·</span>
              <span className="font-medium text-potato-600">
                {progress.finished
                  ? 'Finished'
                  : `${percent} · ${formatRemaining(work.totalSeconds, position)}`}
              </span>
            </>
          )}
        </div>
      </div>
    </Link>
  );
}
