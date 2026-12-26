'use client';

import { useEffect, useState } from 'react';
import { SheetShell } from './SheetShell';

export const SLEEP_PRESETS_MINUTES = [5, 15, 30, 45, 60] as const;

export interface SleepTimerSheetProps {
  open: boolean;
  onClose: () => void;
  sleep: {
    active: boolean;
    endsAt: number | null;
    endOfChapter: boolean;
  };
  onSetMinutes: (minutes: number | null) => void;
  onSetEndOfChapter: (enabled: boolean) => void;
}

function remainingLabel(endsAt: number | null): string | null {
  if (endsAt === null) return null;
  const remainingMs = endsAt - Date.now();
  if (remainingMs <= 0) return 'ending now';
  const minutes = Math.floor(remainingMs / 60_000);
  const seconds = Math.floor((remainingMs % 60_000) / 1000);
  return minutes > 0 ? `${minutes} min left` : `${seconds}s left`;
}

/**
 * Sleep timer menu: fixed minutes stop playback via the engine (so it also
 * works with the screen off on Android); "End of chapter" is evaluated by the
 * store against chapter boundaries.
 */
export function SleepTimerSheet({
  open,
  onClose,
  sleep,
  onSetMinutes,
  onSetEndOfChapter,
}: SleepTimerSheetProps) {
  // Re-render the countdown while the sheet is open with a minute timer.
  const [, setTick] = useState(0);
  useEffect(() => {
    if (!open || sleep.endsAt === null) return;
    const timer = setInterval(() => setTick((value) => value + 1), 15_000);
    return () => clearInterval(timer);
  }, [open, sleep.endsAt]);

  const remaining = remainingLabel(sleep.endsAt);

  return (
    <SheetShell open={open} title="Sleep timer" onClose={onClose}>
      <p className="pb-3 text-xs text-[var(--muted)]">
        {sleep.active
          ? sleep.endOfChapter
            ? 'Playback will pause at the end of this chapter.'
            : remaining
              ? `Playback will pause in ${remaining}.`
              : 'Sleep timer is on.'
          : 'Stop playback automatically.'}
      </p>

      <div className="grid grid-cols-3 gap-2">
        {SLEEP_PRESETS_MINUTES.map((minutes) => (
          <button
            key={minutes}
            type="button"
            onClick={() => {
              onSetMinutes(minutes);
              onClose();
            }}
            className="flex min-h-[44px] items-center justify-center rounded-xl border border-[var(--card-border)] px-3 text-sm font-medium transition-colors hover:bg-black/5 dark:hover:bg-white/5"
          >
            {minutes} min
          </button>
        ))}
      </div>

      <button
        type="button"
        onClick={() => {
          onSetEndOfChapter(!sleep.endOfChapter);
          onClose();
        }}
        aria-pressed={sleep.endOfChapter}
        className={`mt-2 flex min-h-[44px] w-full items-center justify-between rounded-xl border px-4 text-sm font-medium transition-colors ${
          sleep.endOfChapter
            ? 'border-[var(--accent)] bg-[var(--accent)]/10 text-[var(--accent)]'
            : 'border-[var(--card-border)] hover:bg-black/5 dark:hover:bg-white/5'
        }`}
      >
        <span>End of chapter</span>
        <span aria-hidden="true">{sleep.endOfChapter ? '✓' : ''}</span>
      </button>

      <button
        type="button"
        onClick={() => {
          onSetMinutes(null);
          onSetEndOfChapter(false);
          onClose();
        }}
        disabled={!sleep.active}
        className="btn-secondary mt-3 min-h-[44px] w-full"
      >
        Turn off timer
      </button>
    </SheetShell>
  );
}
