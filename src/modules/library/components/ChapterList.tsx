'use client';

import type { Chapter } from '@/modules/library/audio/types';
import { formatClock } from './Timeline';

export interface ChapterListProps {
  chapters: Chapter[];
  currentIndex: number;
  onSelect: (index: number) => void;
  className?: string;
}

/**
 * Chapter list with the current chapter highlighted. Each row is a 44 px
 * target and seeks through the store (which persists progress on the seek).
 */
export function ChapterList({ chapters, currentIndex, onSelect, className = '' }: ChapterListProps) {
  if (chapters.length === 0) {
    return (
      <p className={`px-1 py-3 text-sm text-[var(--muted)] ${className}`}>
        No chapters for this recording.
      </p>
    );
  }

  return (
    <ol className={`divide-y divide-[var(--card-border)] ${className}`} aria-label="Chapters">
      {chapters.map((chapter, index) => {
        const current = index === currentIndex;
        return (
          <li key={`${chapter.startMs}-${index}`}>
            <button
              type="button"
              onClick={() => onSelect(index)}
              aria-current={current ? 'true' : undefined}
              className={`flex min-h-[44px] w-full items-center gap-3 px-3 py-2 text-left transition-colors ${
                current
                  ? 'border-l-2 border-[var(--accent)] bg-[var(--accent)]/10 font-semibold'
                  : 'border-l-2 border-transparent hover:bg-black/5 dark:hover:bg-white/5'
              }`}
            >
              <span className="w-6 shrink-0 text-right text-xs tabular-nums text-[var(--muted)]">
                {index + 1}
              </span>
              <span className="min-w-0 flex-1">
                <span className="block truncate text-sm">{chapter.title}</span>
                <span className="block text-[11px] tabular-nums text-[var(--muted)]">
                  {formatClock(chapter.startMs)}
                  {chapter.endMs !== undefined
                    ? ` – ${formatClock(chapter.endMs)}`
                    : ''}
                </span>
              </span>
            </button>
          </li>
        );
      })}
    </ol>
  );
}
