/**
 * Display helpers for the audiobook library.
 *
 * Durations are human-first ("12 hr 4 min") for cards and headers, while
 * chapter rows and the resume button use a compact clock ("1:04:33") so they
 * line up in a list. All functions are pure and tolerate null/NaN wire values.
 */

/** Coerce a wire value to a non-negative number of seconds. */
export function toSeconds(value: number | string | null | undefined): number {
  const parsed = typeof value === 'string' ? Number(value) : value;
  if (typeof parsed !== 'number' || !Number.isFinite(parsed) || parsed <= 0) {
    return 0;
  }
  return parsed;
}

/** `12 hr 4 min`, `4 min`, `42 sec` (rounded to the nearest second). */
export function formatDuration(totalSeconds: number | null | undefined): string {
  const seconds = Math.round(toSeconds(totalSeconds));
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  if (hours > 0) {
    return minutes > 0 ? `${hours} hr ${minutes} min` : `${hours} hr`;
  }
  if (minutes > 0) {
    return `${minutes} min`;
  }
  return `${seconds} sec`;
}

/** `1:04:33` for hours, `4:33` otherwise. Used for chapter starts/positions. */
export function formatClock(totalSeconds: number | null | undefined): string {
  const seconds = Math.round(toSeconds(totalSeconds));
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const remainder = seconds % 60;
  const pad = (value: number) => String(value).padStart(2, '0');
  return hours > 0
    ? `${hours}:${pad(minutes)}:${pad(remainder)}`
    : `${minutes}:${pad(remainder)}`;
}

/** Clamp a 0..1 fraction for progress bars. */
export function progressFraction(
  positionSeconds: number | null | undefined,
  durationSeconds: number | null | undefined,
): number {
  const duration = toSeconds(durationSeconds);
  if (duration <= 0) return 0;
  const fraction = toSeconds(positionSeconds) / duration;
  return Math.min(1, Math.max(0, fraction));
}

/** `37%` (rounded, clamped) for labels. */
export function formatProgressPercent(
  positionSeconds: number | null | undefined,
  durationSeconds: number | null | undefined,
): string {
  return `${Math.round(progressFraction(positionSeconds, durationSeconds) * 100)}%`;
}

/** `3 hr 2 min left`, or `Finished` once the end is reached. */
export function formatRemaining(
  durationSeconds: number | null | undefined,
  positionSeconds: number | null | undefined,
): string {
  const duration = toSeconds(durationSeconds);
  const remaining = duration - toSeconds(positionSeconds);
  if (duration <= 0) return formatDuration(0);
  if (remaining <= 0) return 'Finished';
  return `${formatDuration(remaining)} left`;
}

/** True when progress is effectively at the end of the recording. */
export function isFinished(
  positionSeconds: number | null | undefined,
  durationSeconds: number | null | undefined,
  finished?: boolean | null,
): boolean {
  if (finished) return true;
  const duration = toSeconds(durationSeconds);
  if (duration <= 0) return false;
  return toSeconds(positionSeconds) >= duration - 5;
}

/**
 * Copy for the primary play button.
 *
 * `Start listening` for a fresh book, `Resume at 2:05` once there is real
 * progress, and `Finished` when the listener reached the end.
 */
export function resumeLabel(
  positionSeconds: number | null | undefined,
  durationSeconds: number | null | undefined,
  finished?: boolean | null,
): string {
  if (isFinished(positionSeconds, durationSeconds, finished)) {
    return 'Finished';
  }
  const position = toSeconds(positionSeconds);
  if (position < 5) {
    return 'Start listening';
  }
  return `Resume at ${formatClock(position)}`;
}

/** Friendly label for an import source badge. */
export function sourceLabel(source: string | null | undefined): string {
  switch ((source ?? '').toLowerCase()) {
    case 'librivox':
      return 'LibriVox';
    case 'upload':
      return 'Uploaded';
    case 'scan':
      return 'Scanned';
    case 'local':
      return 'On device';
    default:
      return source ? source.replace(/_/g, ' ') : 'Library';
  }
}

/** Friendly label for an import job kind. */
export function importKindLabel(kind: string | null | undefined): string {
  switch ((kind ?? '').toLowerCase()) {
    case 'librivox':
      return 'LibriVox';
    case 'scan':
      return 'Folder scan';
    case 'upload':
      return 'Upload';
    default:
      return kind ? kind.replace(/_/g, ' ') : 'Import';
  }
}
