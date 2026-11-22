'use client';

import { SheetShell } from './SheetShell';

export const SPEED_PRESETS = [0.75, 0.9, 1, 1.1, 1.25, 1.5, 1.75, 2] as const;

export interface SpeedSheetProps {
  open: boolean;
  onClose: () => void;
  rate: number;
  onSelect: (rate: number) => void;
}

/** Playback speed picker; the store clamps and persists the rate per load. */
export function SpeedSheet({ open, onClose, rate, onSelect }: SpeedSheetProps) {
  return (
    <SheetShell open={open} title="Playback speed" onClose={onClose}>
      <div className="grid grid-cols-4 gap-2">
        {SPEED_PRESETS.map((preset) => {
          const active = Math.abs(preset - rate) < 0.001;
          return (
            <button
              key={preset}
              type="button"
              aria-pressed={active}
              onClick={() => {
                onSelect(preset);
                onClose();
              }}
              className={`flex min-h-[44px] items-center justify-center rounded-xl border px-2 text-sm font-medium tabular-nums transition-colors ${
                active
                  ? 'border-[var(--accent)] bg-[var(--accent)]/10 text-[var(--accent)]'
                  : 'border-[var(--card-border)] hover:bg-black/5 dark:hover:bg-white/5'
              }`}
            >
              {preset}×
            </button>
          );
        })}
      </div>
      <p className="pt-3 text-xs text-[var(--muted)]">
        Changing speed keeps your place in the book.
      </p>
    </SheetShell>
  );
}
