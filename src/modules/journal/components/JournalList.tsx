'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { formatBytes } from '@/lib/storage/persistence';
import type {
  JournalModality,
  JournalServerSession,
  JournalSessionRecord,
  SessionState,
  TranscriptStatus,
} from '@/modules/journal/lib/types';
import { StateBadge, TranscriptDot } from './StateBadges';

/** Mint seam for cross-origin thumbnails: resolves an entry ticket token. */
export type MintThumbnailTicket = (entryId: string) => Promise<string | null>;

/** Builds the (optionally ticketed) thumbnail URL for an entry. */
export type ThumbnailUrlFor = (entryId: string, token?: string) => string;

/**
 * Mint one signed entry ticket per entry that carries a thumbnail, in
 * parallel. Failures simply leave that entry without a ticket (the row
 * renders its placeholder) — the list itself never breaks. Without a
 * mint seam this is a no-op and thumbnails use the plain cookie URL.
 */
function useThumbnailTickets(
  entries: ReadonlyArray<{ entryId: string; thumbnailUrl?: string | null }>,
  mintThumbnailTicket?: MintThumbnailTicket,
): Record<string, string> {
  const [tickets, setTickets] = useState<Record<string, string>>({});
  const idsKey = [
    ...new Set(
      entries.filter((e) => e.thumbnailUrl).map((e) => e.entryId),
    ),
  ].join('\n');
  useEffect(() => {
    if (!mintThumbnailTicket || !idsKey) return;
    let cancelled = false;
    void Promise.all(
      idsKey
        .split('\n')
        .filter(Boolean)
        .map(async (entryId) => {
          try {
            const token = await mintThumbnailTicket(entryId);
            if (!cancelled && token) {
              setTickets((prev) =>
                prev[entryId] === token ? prev : { ...prev, [entryId]: token },
              );
            }
          } catch {
            // Placeholder for this entry only; never break the list.
          }
        }),
    );
    return () => {
      cancelled = true;
    };
  }, [idsKey, mintThumbnailTicket]);
  return tickets;
}

/**
 * Thumbnail src for one entry. With a mint seam, only a minted ticket
 * yields a URL (pending/failed → null → placeholder); without one the
 * plain server URL is used unchanged (laptop cookie flow).
 */
function resolveThumbnailSrc(
  entryId: string,
  fallbackUrl: string,
  tickets: Record<string, string>,
  mintThumbnailTicket: MintThumbnailTicket | undefined,
  thumbnailUrlFor: ThumbnailUrlFor | undefined,
): string | null {
  if (!mintThumbnailTicket) return fallbackUrl;
  const token = tickets[entryId];
  if (!token) return null;
  if (thumbnailUrlFor) return thumbnailUrlFor(entryId, token);
  const sep = fallbackUrl.includes('?') ? '&' : '?';
  return `${fallbackUrl}${sep}t=${encodeURIComponent(token)}`;
}

/**
 * The merged list view-model: one row per entry, local vault sessions
 * upgraded by their server rows. Phone and laptop sessions on the same
 * day stay separate rows (spec §6.3) — merging here only joins a local
 * session to its OWN server entry, never two devices' entries together.
 */
export interface JournalListEntry {
  id: string;
  entryId: string;
  capturedAt: string;
  tzOffsetMin: number;
  deviceId: string;
  modality: JournalModality;
  durationSec: number;
  summaryText: string | null;
  thumbnailUrl: string | null;
  syncState: SessionState;
  transcriptStatus: TranscriptStatus;
  crisisFlag: boolean;
  deletedAt: string | null;
  /** Bytes of segment data still held on this device (0 when cleared/absent). */
  localBytes: number;
  hasLocalCopy: boolean;
  promptText: string | null;
  energy1To10: number | null;
  mood1To5: number | null;
}

function serverStateToClientState(server: JournalServerSession): SessionState {
  if (server.deletedAt || server.state === 'deleted') return 'on_device';
  if (server.state === 'offloaded' || server.offloadedAt) return 'offloaded';
  if (server.state === 'server_verified') return 'server_verified';
  if (server.state === 'syncing') return 'syncing';
  return 'on_device';
}

export function mergeJournalEntries(
  local: JournalSessionRecord[],
  server: JournalServerSession[],
): JournalListEntry[] {
  const serverByKey = new Map<string, JournalServerSession>();
  for (const row of server) {
    serverByKey.set(row.entryId, row);
    if (row.sessionId && row.sessionId !== row.entryId) {
      serverByKey.set(row.sessionId, row);
    }
  }

  const merged: JournalListEntry[] = [];
  const matchedServerKeys = new Set<string>();

  for (const record of local) {
    const row =
      serverByKey.get(record.entryId ?? record.id) ??
      serverByKey.get(record.id) ??
      serverByKey.get(record.entryId ?? '');
    if (row) matchedServerKeys.add(row.entryId);
    const localBytes = record.segments
      .filter((seg) => !record.clearedSeqs.includes(seg.seq))
      .reduce((sum, seg) => sum + seg.bytes, 0);
    merged.push({
      id: record.id,
      entryId: record.entryId ?? record.id,
      capturedAt: row?.capturedAt || record.capturedAt,
      tzOffsetMin: record.tzOffsetMin,
      deviceId: record.deviceId,
      modality: record.modality,
      durationSec: row ? row.durationSec || record.durationSec : record.durationSec,
      summaryText: row?.summaryText ?? null,
      thumbnailUrl: row?.thumbnailUrl ?? null,
      syncState: row ? serverStateToClientState(row) : record.syncState,
      transcriptStatus: row?.transcriptStatus ?? record.transcriptStatus,
      crisisFlag: row?.crisisFlag ?? false,
      deletedAt: row?.deletedAt ?? null,
      localBytes,
      hasLocalCopy: true,
      promptText: record.promptText ?? row?.promptText ?? null,
      energy1To10: record.energy1To10 ?? row?.energy1To10 ?? null,
      mood1To5: record.mood1To5 ?? row?.mood1To5 ?? null,
    });
  }

  for (const row of server) {
    if (matchedServerKeys.has(row.entryId)) continue;
    merged.push({
      id: row.entryId,
      entryId: row.entryId,
      capturedAt: row.capturedAt,
      tzOffsetMin: 0,
      deviceId: row.deviceId,
      modality: 'video',
      durationSec: row.durationSec,
      summaryText: row.summaryText ?? null,
      thumbnailUrl: row.thumbnailUrl ?? null,
      syncState: serverStateToClientState(row),
      transcriptStatus: row.transcriptStatus,
      crisisFlag: row.crisisFlag ?? false,
      deletedAt: row.deletedAt ?? null,
      localBytes: 0,
      hasLocalCopy: false,
      promptText: row.promptText ?? null,
      energy1To10: row.energy1To10 ?? null,
      mood1To5: row.mood1To5 ?? null,
    });
  }

  return merged.sort((a, b) => b.capturedAt.localeCompare(a.capturedAt));
}

/** Calendar-day key in the capture timezone (device offset preferred). */
export function entryDayKey(entry: Pick<JournalListEntry, 'capturedAt' | 'tzOffsetMin'>): string {
  const ms = Date.parse(entry.capturedAt);
  if (!Number.isFinite(ms)) return entry.capturedAt.slice(0, 10);
  return new Date(ms + (entry.tzOffsetMin ?? 0) * 60_000).toISOString().slice(0, 10);
}

export interface JournalDayGroup {
  dayKey: string;
  entries: JournalListEntry[];
}

export function groupEntriesByDay(entries: JournalListEntry[]): JournalDayGroup[] {
  const groups = new Map<string, JournalListEntry[]>();
  for (const entry of entries) {
    const key = entryDayKey(entry);
    const list = groups.get(key) ?? [];
    list.push(entry);
    groups.set(key, list);
  }
  return [...groups.entries()]
    .sort((a, b) => b[0].localeCompare(a[0]))
    .map(([dayKey, dayEntries]) => ({ dayKey, entries: dayEntries }));
}

/** §6.2 nag thresholds: silent ≤2 days, gentle >3 days or >500 MB, persistent >7 days or >1 GB. */
export type NagLevel = 'silent' | 'gentle' | 'persistent';

export const GENTLE_DAY_THRESHOLD = 3;
export const GENTLE_BYTES_THRESHOLD = 500 * 1024 * 1024;
export const PERSISTENT_DAY_THRESHOLD = 7;
export const PERSISTENT_BYTES_THRESHOLD = 1024 * 1024 * 1024;

export function nagLevel(days: number, bytes: number): NagLevel {
  if (days > PERSISTENT_DAY_THRESHOLD || bytes > PERSISTENT_BYTES_THRESHOLD) {
    return 'persistent';
  }
  if (days > GENTLE_DAY_THRESHOLD || bytes > GENTLE_BYTES_THRESHOLD) {
    return 'gentle';
  }
  return 'silent';
}

export interface OnlyOnDeviceStats {
  days: number;
  bytes: number;
  level: NagLevel;
}

/**
 * Entries that exist only on this device: a local copy is held and the
 * entry is not yet server-verified/offloaded. Server-verified and
 * offloaded entries never count, however long they sit here.
 */
export function onlyOnDeviceStats(entries: JournalListEntry[]): OnlyOnDeviceStats {
  const held = entries.filter(
    (e) =>
      e.hasLocalCopy &&
      (e.syncState === 'on_device' ||
        e.syncState === 'recording' ||
        e.syncState === 'syncing'),
  );
  const days = new Set(held.map(entryDayKey)).size;
  const bytes = held.reduce((sum, e) => sum + e.localBytes, 0);
  return { days, bytes, level: nagLevel(days, bytes) };
}

export function OnlyOnDeviceBanner({ entries }: { entries: JournalListEntry[] }) {
  const stats = onlyOnDeviceStats(entries);
  if (stats.level === 'silent') return null;
  const persistent = stats.level === 'persistent';
  return (
    <p
      role="status"
      className={`rounded-lg border px-3 py-2 text-sm ${
        persistent
          ? 'border-amber-500/50 bg-amber-500/15 text-amber-800 dark:text-amber-200'
          : 'border-[var(--card-border)] bg-[var(--card)] text-[var(--foreground)]'
      }`}
    >
      {stats.days} {stats.days === 1 ? 'day' : 'days'} ({formatBytes(stats.bytes)}) exist only on this
      device. Keep this device connected so they can sync — until then, this device is the only copy.
    </p>
  );
}

function formatOnThisDayDate(iso: string): string {
  const ms = Date.parse(iso);
  if (!Number.isFinite(ms)) return iso.slice(0, 10);
  return new Date(ms).toLocaleDateString([], {
    year: 'numeric',
    month: 'long',
    day: 'numeric',
  });
}

/**
 * "On this day" resurfacing (Task 11): past-year entries for today's
 * calendar day, each linking to its detail view with its date, a one-line
 * summary, and a thumbnail — the server thumbnail when one is carried,
 * otherwise a metadata-preload first frame from the media endpoint.
 * Renders nothing when the server returns no past-year entries.
 */
export function OnThisDaySection({
  entries,
  mediaUrlFor,
  mintThumbnailTicket,
  thumbnailUrlFor,
}: {
  entries: JournalServerSession[];
  mediaUrlFor?: (entryId: string, seq: number) => string;
  mintThumbnailTicket?: MintThumbnailTicket;
  thumbnailUrlFor?: ThumbnailUrlFor;
}) {
  const tickets = useThumbnailTickets(entries, mintThumbnailTicket);
  if (entries.length === 0) return null;
  return (
    <section aria-label="On this day" className="mb-6">
      <h2 className="mb-2 text-sm font-semibold text-[var(--muted)]">On this day</h2>
      <ul className="space-y-2">
        {entries.map((entry) => (
          <li key={entry.entryId}>
            <Link
              href={`/journal/view?entry=${encodeURIComponent(entry.entryId)}`}
              className="flex items-center gap-3 rounded-xl border border-[var(--card-border)] bg-[var(--card)] px-3 py-2.5 transition-colors hover:border-potato-300 dark:hover:border-potato-700"
            >
              {entry.thumbnailUrl &&
              resolveThumbnailSrc(
                entry.entryId,
                entry.thumbnailUrl,
                tickets,
                mintThumbnailTicket,
                thumbnailUrlFor,
              ) ? (
                // eslint-disable-next-line @next/next/no-img-element -- server-served thumbnail, no next/image in static export path
                <img
                  src={
                    resolveThumbnailSrc(
                      entry.entryId,
                      entry.thumbnailUrl,
                      tickets,
                      mintThumbnailTicket,
                      thumbnailUrlFor,
                    ) ?? undefined
                  }
                  alt=""
                  className="h-12 w-20 shrink-0 rounded-lg object-cover"
                />
              ) : entry.thumbnailUrl ? (
                <span
                  aria-hidden
                  className="flex h-12 w-20 shrink-0 items-center justify-center rounded-lg bg-potato-500/10 text-lg"
                >
                  🎥
                </span>
              ) : mediaUrlFor ? (
                <video
                  src={mediaUrlFor(entry.entryId, 0)}
                  preload="metadata"
                  muted
                  playsInline
                  aria-hidden
                  className="h-12 w-20 shrink-0 rounded-lg bg-black object-cover"
                />
              ) : (
                <span
                  aria-hidden
                  className="flex h-12 w-20 shrink-0 items-center justify-center rounded-lg bg-potato-500/10 text-lg"
                >
                  🎥
                </span>
              )}
              <span className="min-w-0 flex-1">
                <span className="block truncate text-sm font-medium text-[var(--foreground)]">
                  {entry.summaryText ?? entry.promptText ?? 'No summary yet'}
                </span>
                <span className="mt-0.5 block text-xs text-[var(--muted)]">
                  {formatOnThisDayDate(entry.capturedAt)}
                </span>
              </span>
            </Link>
          </li>
        ))}
      </ul>
    </section>
  );
}

function formatTimeOfDay(iso: string): string {
  const ms = Date.parse(iso);
  if (!Number.isFinite(ms)) return '';
  return new Date(ms).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
}

function formatDuration(sec: number): string {
  const total = Math.max(0, Math.round(sec));
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  return `${minutes}:${String(seconds).padStart(2, '0')}`;
}

export interface JournalListProps {
  entries: JournalListEntry[];
  /**
   * Vault-export handler (Task 11). When provided, entries held in this
   * device's vault get an Export button; server-only entries never do.
   */
  onExportEntry?: (entry: JournalListEntry) => void;
  /** Entry currently exporting, if any (its button disables). */
  exportingEntryId?: string | null;
  /**
   * Cross-origin thumbnail tickets: when wired (phone WebView), one
   * entry ticket is minted per entry carrying a thumbnail and the
   * `<img>` uses `thumbnailUrlFor(entryId, token)`. Omit for the plain
   * cookie-authenticated thumbnail URL (laptop flow).
   */
  mintThumbnailTicket?: MintThumbnailTicket;
  thumbnailUrlFor?: ThumbnailUrlFor;
}

export function JournalList({
  entries,
  onExportEntry,
  exportingEntryId = null,
  mintThumbnailTicket,
  thumbnailUrlFor,
}: JournalListProps) {
  const tickets = useThumbnailTickets(entries, mintThumbnailTicket);
  const groups = groupEntriesByDay(entries);

  if (entries.length === 0) {
    return (
      <div className="rounded-xl border border-[var(--card-border)] bg-[var(--card)] px-4 py-10 text-center">
        <p className="font-medium text-[var(--foreground)]">No journal entries yet</p>
        <p className="mt-1 text-sm text-[var(--muted)]">
          Record your first entry and it will live on this device until it syncs.
        </p>
        <Link href="/journal/record" className="btn-primary mt-4 inline-flex px-5 py-2.5 text-sm">
          Record an entry
        </Link>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <OnlyOnDeviceBanner entries={entries} />
      {groups.map((group) => (
        <section key={group.dayKey} aria-label={group.dayKey}>
          <h2 className="mb-2 text-sm font-semibold text-[var(--muted)]">{group.dayKey}</h2>
          <ul className="space-y-2">
            {group.entries.map((entry) => (
              <li key={entry.id} className="flex items-stretch gap-2">
                <Link
                  href={`/journal/view?entry=${encodeURIComponent(entry.entryId)}`}
                  className="flex min-w-0 flex-1 items-center gap-3 rounded-xl border border-[var(--card-border)] bg-[var(--card)] px-3 py-2.5 transition-colors hover:border-potato-300 dark:hover:border-potato-700"
                >
                  {entry.thumbnailUrl &&
                  resolveThumbnailSrc(
                    entry.entryId,
                    entry.thumbnailUrl,
                    tickets,
                    mintThumbnailTicket,
                    thumbnailUrlFor,
                  ) ? (
                    // eslint-disable-next-line @next/next/no-img-element -- server-served thumbnail, no next/image in static export path
                    <img
                      src={
                        resolveThumbnailSrc(
                          entry.entryId,
                          entry.thumbnailUrl,
                          tickets,
                          mintThumbnailTicket,
                          thumbnailUrlFor,
                        ) ?? undefined
                      }
                      alt=""
                      className="h-12 w-20 shrink-0 rounded-lg object-cover"
                    />
                  ) : (
                    <span
                      aria-hidden
                      className="flex h-12 w-20 shrink-0 items-center justify-center rounded-lg bg-potato-500/10 text-lg"
                    >
                      {entry.modality === 'audio_only' ? '🎙️' : '🎥'}
                    </span>
                  )}
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-sm font-medium text-[var(--foreground)]">
                      {entry.summaryText ?? entry.promptText ?? 'No summary yet'}
                    </span>
                    <span className="mt-0.5 block text-xs text-[var(--muted)]">
                      {formatTimeOfDay(entry.capturedAt)} · {formatDuration(entry.durationSec)}
                      {entry.crisisFlag ? ' · Flagged' : ''}
                    </span>
                    <span className="mt-1.5 flex flex-wrap items-center gap-2">
                      <StateBadge state={entry.syncState} deletedAt={entry.deletedAt} />
                      <TranscriptDot status={entry.transcriptStatus} />
                    </span>
                  </span>
                </Link>
                {onExportEntry && entry.hasLocalCopy && !entry.deletedAt ? (
                  <button
                    type="button"
                    disabled={exportingEntryId === entry.id}
                    aria-label={
                      exportingEntryId === entry.id ? 'Exporting entry' : 'Export entry'
                    }
                    onClick={() => onExportEntry(entry)}
                    className="btn-secondary shrink-0 self-center px-3 py-2 text-xs disabled:opacity-50"
                  >
                    {exportingEntryId === entry.id ? 'Exporting…' : 'Export'}
                  </button>
                ) : null}
              </li>
            ))}
          </ul>
        </section>
      ))}
    </div>
  );
}
