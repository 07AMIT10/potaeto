'use client';

import { distance, duration, pace } from '@/modules/movement/lib/format';
import type { MovementKind, MovementSplit } from '@/modules/movement/lib/types';

export interface SplitsTableProps {
  laps: MovementSplit[];
  kind: MovementKind;
  /** Index of the currently highlighted split, when selection is enabled. */
  selectedIdx?: number | null;
  /** Selecting a split toggles it; `null` clears the highlight. */
  onSelect?: (idx: number | null) => void;
}

/**
 * Derived 1 km splits. Duration and pace are elapsed-time values from the
 * pipeline's split boundaries; the header carries the moving-time pace.
 *
 * When `onSelect` is supplied each split number is a real button, so a row can
 * be chosen with a keyboard or a screen reader without leaving the table.
 */
export function SplitsTable({
  laps,
  kind,
  selectedIdx = null,
  onSelect,
}: SplitsTableProps) {
  const selectable = typeof onSelect === 'function';
  return (
    <section data-testid="splits" className="card min-w-0 p-4" aria-label="Splits">
      <h2 className="text-sm font-semibold text-[var(--foreground)]">Splits</h2>
      {laps.length === 0 ? (
        <p className="mt-2 text-xs text-[var(--muted)]">
          No splits were derived for this session.
        </p>
      ) : (
        <div className="mt-3 -mx-1 overflow-x-auto px-1">
          <table className="w-full text-left text-xs">
            <caption className="sr-only">Splits for this session</caption>
            <thead>
              <tr className="text-[10px] uppercase tracking-wide text-[var(--muted)]">
                <th scope="col" className="py-1.5 pr-2 font-semibold">
                  Split
                </th>
                <th scope="col" className="py-1.5 pr-2 font-semibold">
                  Distance
                </th>
                <th scope="col" className="py-1.5 pr-2 font-semibold">
                  Elapsed
                </th>
                <th scope="col" className="py-1.5 font-semibold">
                  Elapsed pace
                </th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[var(--card-border)]">
              {laps.map((lap) => {
                const splitPace =
                  lap.distanceM > 0
                    ? lap.durationS / (lap.distanceM / 1000)
                    : null;
                const selected = selectedIdx === lap.idx;
                return (
                  <tr key={lap.idx} className="tabular-nums">
                    <th scope="row" className="py-2 pr-2 font-medium text-[var(--foreground)]">
                      {selectable ? (
                        <button
                          type="button"
                          aria-label={`Split ${lap.idx + 1}`}
                          aria-pressed={selected}
                          onClick={() =>
                            onSelect?.(selected ? null : lap.idx)
                          }
                          className={`min-h-8 rounded px-1.5 py-0.5 underline decoration-dotted underline-offset-2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-potato-500 ${
                            selected ? 'bg-potato-500/15 text-potato-600' : ''
                          }`}
                        >
                          {lap.idx + 1}
                        </button>
                      ) : (
                        lap.idx + 1
                      )}
                    </th>
                    <td className="py-2 pr-2 text-[var(--muted)]">
                      {distance(lap.distanceM)}
                    </td>
                    <td className="py-2 pr-2 text-[var(--muted)]">
                      {duration(lap.durationS)}
                    </td>
                    <td
                      className={`py-2 ${
                        kind === 'run'
                          ? 'font-semibold text-[var(--foreground)]'
                          : 'text-[var(--muted)]'
                      }`}
                    >
                      {pace(splitPace)}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
