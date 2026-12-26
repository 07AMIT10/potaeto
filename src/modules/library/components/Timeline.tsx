// pii-scan: allow-private-ip-file — Tailwind arbitrary selectors contain `::`
'use client';

import { useState } from 'react';
import type { Chapter } from '@/modules/library/audio/types';

export function formatClock(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return '0:00';
  const totalSeconds = Math.floor(ms / 1000);
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  const pad = (value: number) => String(value).padStart(2, '0');
  return hours > 0 ? `${hours}:${pad(minutes)}:${pad(seconds)}` : `${minutes}:${pad(seconds)}`;
}

/** `-12:34` style label for the remaining-time side of the scrubber. */
export function formatRemaining(positionMs: number, durationMs: number): string {
  const remaining = Math.max(0, durationMs - positionMs);
  return durationMs > 0 ? `-${formatClock(remaining)}` : '--:--';
}

export interface TimelineProps {
  positionMs: number;
  durationMs: number;
  chapters?: Chapter[];
  /** Called once, on release (pointer/keyboard/blur) with a 1 s quantised value. */
  onSeek: (positionMs: number) => void;
  disabled?: boolean;
  label?: string;
  className?: string;
}

/**
 * Coarse scrubber: dragging only paints a local draft, and the seek commits on
 * release so a long book does not issue dozens of range requests. Chapter
 * boundaries are drawn as ticks above the track.
 */
export function Timeline({
  positionMs,
  durationMs,
  chapters = [],
  onSeek,
  disabled = false,
  label = 'Playback position',
  className = '',
}: TimelineProps) {
  const [draftMs, setDraftMs] = useState<number | null>(null);
  const max = Math.max(1, Math.round(durationMs));
  const value = Math.min(Math.max(draftMs ?? positionMs, 0), max);
  const progress = durationMs > 0 ? (value / durationMs) * 100 : 0;

  const commit = () => {
    if (draftMs === null) return;
    const target = Math.max(0, Math.min(max, Math.round(draftMs / 1000) * 1000));
    setDraftMs(null);
    if (target !== Math.round(positionMs)) onSeek(target);
  };

  return (
    <div className={`select-none ${className}`}>
      <div className="relative flex h-11 items-center">
        <div
          aria-hidden="true"
          className="pointer-events-none absolute inset-x-0 top-1/2 h-1.5 -translate-y-1/2 overflow-hidden rounded-full bg-black/10 dark:bg-white/15"
        >
          <div
            className="h-full rounded-full bg-[var(--accent)] transition-[width] duration-150"
            style={{ width: `${Math.min(100, Math.max(0, progress))}%` }}
          />
        </div>

        <input
          type="range"
          min={0}
          max={max}
          step={1000}
          value={Math.round(value)}
          disabled={disabled || durationMs <= 0}
          aria-label={label}
          aria-valuetext={`${formatClock(value)} of ${formatClock(durationMs)}`}
          onChange={(event) => setDraftMs(Number(event.target.value))}
          onPointerUp={commit}
          onPointerCancel={() => setDraftMs(null)}
          onTouchEnd={commit}
          onKeyUp={commit}
          onBlur={commit}
          className="absolute inset-0 z-10 h-11 w-full cursor-pointer appearance-none bg-transparent accent-[var(--accent)] disabled:cursor-not-allowed [&::-moz-range-thumb]:h-4 [&::-moz-range-thumb]:w-4 [&::-moz-range-thumb]:rounded-full [&::-moz-range-thumb]:border-0 [&::-moz-range-thumb]:bg-[var(--accent)] [&::-moz-range-track]:bg-transparent [&::-webkit-slider-runnable-track]:h-1.5 [&::-webkit-slider-runnable-track]:bg-transparent [&::-webkit-slider-thumb]:h-4 [&::-webkit-slider-thumb]:w-4 [&::-webkit-slider-thumb]:appearance-none [&::-webkit-slider-thumb]:rounded-full [&::-webkit-slider-thumb]:bg-[var(--accent)] [&::-webkit-slider-thumb]:shadow"
        />

        <div aria-hidden="true" className="pointer-events-none absolute inset-x-0 top-1/2 z-20 h-3 -translate-y-1/2">
          {chapters.map((chapter, index) =>
            chapter.startMs > 0 && durationMs > 0 ? (
              <span
                key={`${chapter.startMs}-${index}`}
                className="absolute top-0 h-3 w-px bg-[var(--foreground)]/30"
                style={{ left: `${Math.min(100, (chapter.startMs / durationMs) * 100)}%` }}
              />
            ) : null,
          )}
        </div>
      </div>

      <div className="flex items-center justify-between text-[11px] tabular-nums text-[var(--muted)]">
        <span>{formatClock(value)}</span>
        <span>{formatRemaining(value, durationMs)}</span>
      </div>
    </div>
  );
}
