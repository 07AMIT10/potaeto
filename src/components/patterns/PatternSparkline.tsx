'use client';

import type { EpisodeInfo } from '@/lib/core/types';

export interface PatternSparklineProps {
  occurrences: EpisodeInfo[];
  /** How many days back to draw. Defaults to 14. */
  days?: number;
  /** Reference time for the right edge of the chart; passed in to keep render pure. */
  now: number;
}

const DAY_MS = 24 * 60 * 60 * 1000;

export function PatternSparkline({ occurrences, days = 14, now }: PatternSparklineProps) {
  const buckets = new Array<number>(days).fill(0);

  for (const occurrence of occurrences) {
    const daysAgo = Math.floor((now - occurrence.startMs) / DAY_MS);
    const index = days - 1 - daysAgo;
    if (index >= 0 && index < days) buckets[index] += 1;
  }

  const total = buckets.reduce((sum, count) => sum + count, 0);
  const peak = Math.max(1, ...buckets);

  if (total === 0) {
    return (
      <p className="text-xs text-[var(--muted)]" data-testid="sparkline-empty">
        No occurrences in the last {days} days yet.
      </p>
    );
  }

  const barWidth = 100 / days;

  return (
    <figure className="space-y-1" data-testid="pattern-sparkline">
      <svg
        viewBox="0 0 100 32"
        preserveAspectRatio="none"
        role="img"
        aria-label={`${total} occurrence${total === 1 ? '' : 's'} over the last ${days} days`}
        className="w-full h-10"
      >
        {buckets.map((count, index) => {
          const height = count === 0 ? 2 : Math.max(4, (count / peak) * 30);
          return (
            <rect
              key={index}
              x={index * barWidth + 0.5}
              y={32 - height}
              width={Math.max(1, barWidth - 1.5)}
              height={height}
              rx={0.8}
              className={count === 0 ? 'fill-black/10 dark:fill-white/10' : 'fill-potato-500'}
            >
              <title>
                {index === days - 1 ? 'Today' : `${days - 1 - index} day(s) ago`}: {count} occurrence
                {count === 1 ? '' : 's'}
              </title>
            </rect>
          );
        })}
      </svg>
      <figcaption className="flex justify-between text-[0.65rem] text-[var(--muted)]">
        <span>{days} days ago</span>
        <span>{total} occurrence{total === 1 ? '' : 's'}</span>
        <span>today</span>
      </figcaption>
    </figure>
  );
}
