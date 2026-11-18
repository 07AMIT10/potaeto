'use client';

import { useMemo, useState } from 'react';
import type { TelemetryWindow } from '@/lib/core/types';

export interface TelemetryChartProps {
  points: Array<{ t: number; values: Record<string, number | null> }>;
  fields: string[];
  window: TelemetryWindow;
  onWindowChange: (window: TelemetryWindow) => void;
  alerts?: Array<{ field: string; t: number; message: string }>;
  loading?: boolean;
  error?: string | null;
}

const WINDOWS: Array<{ id: TelemetryWindow; label: string }> = [
  { id: '5m', label: '5 min' },
  { id: '1h', label: '1 h' },
  { id: '24h', label: '24 h' },
  { id: '7d', label: '7 d' },
];

const COLORS = ['#f97316', '#0ea5e9', '#22c55e', '#a855f7', '#eab308', '#ef4444'];
const MAX_POINTS = 2000;
const PAD = 8;

/**
 * Alert metrics come from the core under the raw firmware/alert names, while
 * the history API exposes canonical chart names. Map them so an alert actually
 * lands on its series (`temperature`/`cpu_temp` → `temp`).
 */
const ALERT_FIELD_ALIASES: Record<string, string> = {
  temperature: 'temp',
  temp: 'temp',
  tempc: 'temp',
  cpu_temp: 'temp',
  humidity: 'hum',
  hum: 'hum',
  pressure: 'press',
  presshpa: 'press',
  press: 'press',
  proximity: 'prox',
  prox: 'prox',
  a: 'light',
  light: 'light',
  snd: 'sound',
  sound: 'sound',
};

export function canonicalAlertField(field: string): string {
  const normalized = field.trim().toLowerCase();
  return ALERT_FIELD_ALIASES[normalized] ?? field.trim();
}

function colorFor(field: string, fields: string[]): string {
  const index = Math.max(0, fields.indexOf(field));
  return COLORS[index % COLORS.length];
}

function extent(values: number[]): { min: number; max: number } {
  if (values.length === 0) return { min: 0, max: 1 };
  let min = values[0];
  let max = values[0];
  for (const value of values) {
    if (value < min) min = value;
    if (value > max) max = value;
  }
  if (min === max) {
    const pad = Math.abs(min) * 0.05 || 1;
    return { min: min - pad, max: max + pad };
  }
  return { min, max };
}

/**
 * Lightweight SVG time-series chart for stored telemetry.
 *
 * Every field gets its own line and its own vertical scale (so a pressure
 * series does not flatten a temperature series); the selected field drives the
 * y-axis labels. No chart library, no canvas, and no fake line when empty.
 */
export function TelemetryChart({
  points,
  fields,
  window,
  onWindowChange,
  alerts = [],
  loading = false,
  error = null,
}: TelemetryChartProps) {
  const [selectedField, setSelectedField] = useState<string>(fields[0] ?? '');
  const [hoverIndex, setHoverIndex] = useState<number | null>(null);

  const visible = useMemo(
    () => [...points].sort((a, b) => a.t - b.t).slice(-MAX_POINTS),
    [points],
  );

  const timeExtent = useMemo(() => {
    if (visible.length === 0) return { min: 0, max: 1 };
    let min = visible[0].t;
    let max = visible[0].t;
    for (const point of visible) {
      if (point.t < min) min = point.t;
      if (point.t > max) max = point.t;
    }
    if (min === max) return { min: min - 1, max: max + 1 };
    return { min, max };
  }, [visible]);

  const windowAlerts = useMemo(
    () =>
      alerts
        .map((alert) => ({ ...alert, field: canonicalAlertField(alert.field) }))
        .filter(
          (alert) =>
            fields.includes(alert.field) &&
            alert.t >= timeExtent.min &&
            alert.t <= timeExtent.max,
        ),
    [alerts, fields, timeExtent],
  );

  const fieldExtents = useMemo(() => {
    const result: Record<string, { min: number; max: number }> = {};
    for (const field of fields) {
      const values = visible
        .map((point) => point.values[field])
        .filter((value): value is number => typeof value === 'number' && Number.isFinite(value));
      result[field] = extent(values);
    }
    return result;
  }, [fields, visible]);

  const xFor = (t: number) =>
    PAD + ((t - timeExtent.min) / (timeExtent.max - timeExtent.min)) * (100 - PAD * 2);

  const yFor = (field: string, value: number) => {
    const range = fieldExtents[field] ?? { min: 0, max: 1 };
    return 100 - PAD - ((value - range.min) / (range.max - range.min)) * (100 - PAD * 2);
  };

  const paths = useMemo(() => {
    const result: Record<string, string> = {};
    for (const field of fields) {
      let path = '';
      let penDown = false;
      for (const point of visible) {
        const value = point.values[field];
        if (typeof value !== 'number' || !Number.isFinite(value)) {
          penDown = false;
          continue;
        }
        const command = penDown ? 'L' : 'M';
        path += `${command}${xFor(point.t).toFixed(2)},${yFor(field, value).toFixed(2)} `;
        penDown = true;
      }
      result[field] = path.trim();
    }
    return result;
    // xFor/yFor derive from the memoized extents above.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [fields, visible, timeExtent, fieldExtents]);

  const activeField = fields.includes(selectedField) ? selectedField : fields[0] ?? '';
  const activeRange = activeField ? fieldExtents[activeField] : undefined;
  const hasData = visible.length > 0 && fields.length > 0;
  const hoveredPoint = hoverIndex !== null ? visible[hoverIndex] : null;

  const handlePointerMove = (event: React.PointerEvent<SVGSVGElement>) => {
    if (!hasData) return;
    const rect = event.currentTarget.getBoundingClientRect();
    if (!rect.width) return;
    const ratio = Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width));
    const target = timeExtent.min + ratio * (timeExtent.max - timeExtent.min);
    let nearest = 0;
    let best = Number.POSITIVE_INFINITY;
    visible.forEach((point, index) => {
      const distance = Math.abs(point.t - target);
      if (distance < best) {
        best = distance;
        nearest = index;
      }
    });
    setHoverIndex(nearest);
  };

  return (
    <section className="card p-5 space-y-4" data-testid="telemetry-chart">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h3 className="text-base font-semibold text-[var(--foreground)]">Telemetry History</h3>
          <p className="text-xs text-[var(--muted)]">
            Stored sensor frames, averaged into time buckets.
          </p>
        </div>
        <div className="flex items-center gap-1.5" role="group" aria-label="Telemetry time window">
          {WINDOWS.map((option) => (
            <button
              key={option.id}
              type="button"
              data-testid={`telemetry-window-${option.id}`}
              aria-pressed={window === option.id}
              onClick={() => onWindowChange(option.id)}
              className={`px-2.5 py-1 rounded-lg text-xs font-semibold border transition-colors ${
                window === option.id
                  ? 'bg-potato-500 text-white border-potato-600'
                  : 'border-[var(--card-border)] text-[var(--foreground)] hover:bg-black/5 dark:hover:bg-white/5'
              }`}
            >
              {option.label}
            </button>
          ))}
        </div>
      </div>

      {error ? (
        <div
          role="alert"
          className="p-3 rounded-xl text-xs bg-amber-50 dark:bg-amber-950/40 text-amber-800 dark:text-amber-200 border border-amber-200 dark:border-amber-800"
        >
          ⚠️ {error}
        </div>
      ) : loading ? (
        <p className="text-xs text-[var(--muted)]">Loading telemetry…</p>
      ) : !hasData ? (
        <p className="text-xs text-[var(--muted)]" data-testid="telemetry-chart-empty">
          No telemetry for this window.
        </p>
      ) : (
        <>
          <svg
            role="img"
            aria-label="Telemetry time-series chart"
            viewBox="0 0 100 100"
            preserveAspectRatio="none"
            className="w-full h-48 touch-pan-y"
            onPointerMove={handlePointerMove}
            onPointerLeave={() => setHoverIndex(null)}
          >
            <desc>
              {`${visible.length} points across ${fields.join(', ')}. Selected field: ${activeField}.`}
            </desc>
            {[25, 50, 75].map((line) => (
              <line
                key={line}
                x1={PAD}
                x2={100 - PAD}
                y1={line}
                y2={line}
                stroke="currentColor"
                strokeOpacity="0.12"
                strokeWidth="0.4"
              />
            ))}
            {fields.map((field) => (
              <path
                key={field}
                data-testid={`telemetry-chart-line-${field}`}
                d={paths[field]}
                fill="none"
                stroke={colorFor(field, fields)}
                strokeWidth="1.2"
                strokeLinejoin="round"
                strokeLinecap="round"
                vectorEffect="non-scaling-stroke"
                opacity={field === activeField ? 1 : 0.55}
              />
            ))}
            {windowAlerts.map((alert, index) => {
                const x = Math.min(100 - PAD, Math.max(PAD, xFor(alert.t)));
                return (
                  <circle
                    key={`${alert.field}-${alert.t}-${index}`}
                    data-testid={`telemetry-alert-marker-${alert.field}-${index}`}
                    cx={x}
                    cy={PAD / 2}
                    r="1.6"
                    fill="#ef4444"
                  >
                    <title>{alert.message}</title>
                  </circle>
                );
              })}
            {hoveredPoint && (
              <g pointerEvents="none">
                <line
                  x1={xFor(hoveredPoint.t)}
                  x2={xFor(hoveredPoint.t)}
                  y1={PAD}
                  y2={100 - PAD}
                  stroke="currentColor"
                  strokeOpacity="0.35"
                  strokeWidth="0.5"
                />
                {fields.map((field) => {
                  const value = hoveredPoint.values[field];
                  if (typeof value !== 'number' || !Number.isFinite(value)) return null;
                  return (
                    <circle
                      key={field}
                      cx={xFor(hoveredPoint.t)}
                      cy={yFor(field, value)}
                      r="1.4"
                      fill={colorFor(field, fields)}
                    />
                  );
                })}
              </g>
            )}
          </svg>

          {hoveredPoint && (
            <div
              data-testid="telemetry-tooltip"
              className="text-xs rounded-lg border border-[var(--card-border)] p-2 space-y-0.5"
            >
              <div className="font-semibold text-[var(--foreground)]">
                {new Date(hoveredPoint.t * 1000).toLocaleString()}
              </div>
              {fields.map((field) => {
                const value = hoveredPoint.values[field];
                return (
                  <div key={field} className="flex items-center justify-between gap-4">
                    <span style={{ color: colorFor(field, fields) }}>{field}</span>
                    <span className="font-mono text-[var(--muted)]">
                      {typeof value === 'number' ? value.toFixed(2) : '--'}
                    </span>
                  </div>
                );
              })}
            </div>
          )}

          <div className="flex flex-wrap items-center gap-2">
            {fields.map((field) => (
              <button
                key={field}
                type="button"
                data-testid={`telemetry-legend-${field}`}
                aria-pressed={field === activeField}
                onClick={() => setSelectedField(field)}
                className={`inline-flex items-center gap-1.5 px-2 py-1 rounded-lg text-xs border ${
                  field === activeField
                    ? 'border-potato-400 bg-potato-50 dark:bg-potato-950/40'
                    : 'border-transparent hover:bg-black/5 dark:hover:bg-white/5'
                }`}
              >
                <span
                  className="w-2 h-2 rounded-full"
                  style={{ backgroundColor: colorFor(field, fields) }}
                />
                <span className="text-[var(--foreground)]">{field}</span>
              </button>
            ))}
          </div>

          {activeRange && (
            <p className="text-[10px] text-[var(--muted)] font-mono">
              {activeField} axis: {activeRange.min.toFixed(2)} → {activeRange.max.toFixed(2)}
            </p>
          )}

          <p className="sr-only" data-testid="telemetry-chart-summary">
            {visible.length} points across {fields.length} fields, window {window}.
          </p>
        </>
      )}
    </section>
  );
}
