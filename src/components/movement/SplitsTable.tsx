'use client';

import { distance, duration, pace } from '@/lib/movement/format';
import type { MovementKind, MovementSplit } from '@/lib/movement/types';

export interface SplitsTableProps {
  laps: MovementSplit[];
  kind: MovementKind;
}

/**
 * Derived 1 km splits. Duration and pace are elapsed-time values from the
 * pipeline's split boundaries; the header carries the moving-time pace.
 */
export function SplitsTable({ laps, kind }: SplitsTableProps) {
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
                return (
                  <tr key={lap.idx} className="tabular-nums">
                    <th scope="row" className="py-2 pr-2 font-medium text-[var(--foreground)]">
                      {lap.idx + 1}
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
