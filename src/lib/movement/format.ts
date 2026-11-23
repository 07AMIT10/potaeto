/**
 * Small, dependency-free formatters shared by the Movement views and cards.
 *
 * The archive stores SI units and UTC instants. Conversion to the owner's
 * display units happens here, and nowhere else in the UI. A missing value is
 * always an em dash, never a zero: the archive must not invent numbers.
 */

const DASH = '—';

function finite(value: number | null | undefined): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

/** `3725` → `1:02:05`; below an hour, `125` → `2:05`. */
export function duration(seconds: number | null | undefined): string {
  const total = finite(seconds);
  if (total === null || total < 0) return DASH;
  const whole = Math.round(total);
  const hours = Math.floor(whole / 3600);
  const minutes = Math.floor((whole % 3600) / 60);
  const secs = whole % 60;
  const pad = (value: number): string => String(value).padStart(2, '0');
  return hours > 0
    ? `${hours}:${pad(minutes)}:${pad(secs)}`
    : `${minutes}:${pad(secs)}`;
}

/** `3218` metres → `3.2 km`; under a kilometre, `840` → `840 m`. */
export function distance(metres: number | null | undefined): string {
  const value = finite(metres);
  if (value === null || value < 0) return DASH;
  // Round first: 999.6 m is 1000 m and must render as a kilometre, not "1000 m".
  const rounded = Math.round(value);
  if (rounded < 1000) return `${rounded} m`;
  return `${(value / 1000).toFixed(1)} km`;
}

/** `330` seconds per kilometre → `5:30 /km`; a missing or zero pace is `—`. */
export function pace(secondsPerKm: number | null | undefined): string {
  const value = finite(secondsPerKm);
  if (value === null || value <= 0) return DASH;
  const whole = Math.round(value);
  const minutes = Math.floor(whole / 60);
  const secs = whole % 60;
  return `${minutes}:${String(secs).padStart(2, '0')} /km`;
}

/**
 * A session's local calendar date (`YYYY-MM-DD`).
 *
 * `started_at` is UTC; `tz_offset_min` is the offset captured at the session's
 * location, so the date is the one the owner actually walked on.
 */
export function localDate(
  iso: string | null | undefined,
  offsetMinutes: number | null | undefined,
): string {
  if (!iso) return '';
  const parsed = Date.parse(iso);
  const offset = finite(offsetMinutes) ?? 0;
  if (!Number.isFinite(parsed)) return iso.slice(0, 10);
  return new Date(parsed + offset * 60_000).toISOString().slice(0, 10);
}

export const format = { duration, distance, pace, localDate };
