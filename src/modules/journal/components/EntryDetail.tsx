'use client';

import { useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import { JournalApi } from '@/modules/journal/lib/api';
import type {
  JournalEntryDetail as JournalEntryDetailData,
  JournalSessionRecord,
} from '@/modules/journal/lib/types';
import {
  enqueuePendingDelete,
  readPendingDeletes,
  removePendingDelete,
} from '@/modules/journal/lib/pendingDeletes';
import type { JournalVault } from '@/modules/journal/lib/vault';
import { selectJournalVault } from '@/modules/journal/lib/vault-facade';
import { StateBadge, TranscriptDot } from './StateBadges';

/**
 * Fallback support resources when the server sends none. The single
 * source of truth is the server payload (``crisis_resources``); this
 * client copy is only a fallback for older rows.
 */
export const CRISIS_RESOURCES_TEXT =
  'If you feel you might act on thoughts of harming yourself, contact local emergency services ' +
  'now, or a crisis line in your country — in the US and Canada you can call or text 988 any ' +
  'time. Tell someone you trust what is happening. You do not have to carry this alone, and ' +
  'help is available.';

export interface EntryDetailProps {
  entryId: string;
  vault?: JournalVault;
  api?: JournalApi;
  onDeleted?: (entryId: string) => void;
}

function formatTimestamp(sec: number): string {
  const total = Math.max(0, Math.floor(sec));
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  return `${minutes}:${String(seconds).padStart(2, '0')}`;
}

export function EntryDetail(props: EntryDetailProps) {
  const { entryId } = props;
  const [vault] = useState<JournalVault>(() => props.vault ?? selectJournalVault());
  const [api] = useState<JournalApi>(() => props.api ?? new JournalApi());

  const [local, setLocal] = useState<JournalSessionRecord | null>(null);
  const [detail, setDetail] = useState<JournalEntryDetailData | null>(null);
  const [localVideoUrl, setLocalVideoUrl] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [confirmingDelete, setConfirmingDelete] = useState(false);
  const [deleted, setDeleted] = useState(false);
  const [deletePending, setDeletePending] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [mediaTicket, setMediaTicket] = useState<{ entryId: string; token: string } | null>(null);
  const [mediaTicketErrorFor, setMediaTicketErrorFor] = useState<string | null>(null);

  const [currentSeq, setCurrentSeqState] = useState(0);
  const [currentSeqEntryId, setCurrentSeqEntryId] = useState(entryId);
  const pendingSeekRef = useRef<number | null>(null);
  const pendingPlayRef = useRef(false);

  const videoRef = useRef<HTMLVideoElement | null>(null);

  // Reset segment playback when the displayed entry changes.
  if (currentSeqEntryId !== entryId) {
    setCurrentSeqEntryId(entryId);
    setCurrentSeqState(0);
  }
  useEffect(() => {
    pendingSeekRef.current = null;
    pendingPlayRef.current = false;
  }, [entryId]);
  const setCurrentSeq = (seq: number) => {
    setCurrentSeqEntryId(entryId);
    setCurrentSeqState(seq);
  };

  useEffect(() => {
    let cancelled = false;
    let objectUrl: string | null = null;
    (async () => {
      setLoading(true);
      setLoadError(null);
      try {
        const record = await vault.getSession(entryId).catch(() => null);
        if (!cancelled) setLocal(record);
        try {
          if (readPendingDeletes().includes(entryId)) setDeletePending(true);
        } catch {
          // Pending-delete state is advisory on the detail view.
        }

        let serverDetail: JournalEntryDetailData | null = null;
        try {
          if (typeof api.getSessionDetail === 'function') {
            serverDetail = await api.getSessionDetail(entryId);
          }
        } catch {
          serverDetail = null;
        }
        if (!cancelled) setDetail(serverDetail);

        if (!serverDetail && record && record.segments.length > 0) {
          try {
            const blob = await vault.getSegmentBlob(
              record.id,
              record.segments[0].seq,
            );
            if (blob && typeof URL.createObjectURL === 'function') {
              objectUrl = URL.createObjectURL(blob);
              if (!cancelled) setLocalVideoUrl(objectUrl);
            }
          } catch {
            // No local preview available; the metadata below still renders.
          }
        }
        if (!serverDetail && !record && !cancelled) {
          setLoadError('This entry could not be found on this device or the server.');
        }
      } catch (err) {
        if (!cancelled) {
          setLoadError(
            err instanceof Error ? err.message : 'Could not load this entry.',
          );
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
      if (objectUrl) {
        try {
          URL.revokeObjectURL(objectUrl);
        } catch {
          // Already revoked.
        }
      }
    };
  }, [api, entryId, vault]);

  // Cross-origin playback (Tauri WebView): the <video> element can send
  // neither the device bearer nor the SameSite cookie, so server-backed
  // entries mint a signed media ticket first (library mechanism). One
  // entry-bound ticket covers every segment; the local-blob path for
  // unsynced entries never mints. APIs without getMediaTicket (older
  // fakes) fall back to the plain authenticated media URL.
  const hasServerDetail = detail !== null;
  useEffect(() => {
    if (!hasServerDetail || typeof api.getMediaTicket !== 'function') return;
    let cancelled = false;
    api
      .getMediaTicket(entryId)
      .then((ticket) => {
        const token =
          typeof ticket === 'string' ? ticket : (ticket?.token ?? null);
        if (!cancelled && token) {
          setMediaTicket({ entryId, token });
          setMediaTicketErrorFor(null);
        }
      })
      .catch(() => {
        if (!cancelled) setMediaTicketErrorFor(entryId);
      });
    return () => {
      cancelled = true;
    };
  }, [api, entryId, hasServerDetail]);

  const crisisFlag = detail?.crisisFlag ?? false;
  const deletedAt = deleted ? new Date().toISOString() : (detail?.deletedAt ?? null);
  const promptText = detail?.promptText ?? local?.promptText ?? null;
  const energy = detail?.energy1To10 ?? local?.energy1To10 ?? null;
  const mood = detail?.mood1To5 ?? local?.mood1To5 ?? null;
  const summary = detail?.summary ?? null;
  const summaryText = detail?.summaryText ?? null;
  const transcriptStatus = detail?.transcriptStatus ?? local?.transcriptStatus ?? 'pending';
  const syncState = detail
    ? detail.deletedAt || detail.state === 'deleted'
      ? 'on_device'
      : detail.state === 'offloaded' || detail.offloadedAt
        ? 'offloaded'
        : detail.state === 'server_verified'
          ? 'server_verified'
          : detail.state === 'syncing'
            ? 'syncing'
            : 'on_device'
    : (local?.syncState ?? 'on_device');
  const capturedAt = detail?.capturedAt || local?.capturedAt || '';
  // Segment-aware playback applies when the server detail carries segment
  // durations; the local-blob fallback (seq0-only) is unchanged otherwise.
  const serverSegments =
    detail && detail.segments && detail.segments.length > 0
      ? detail.segments
      : null;
  const mediaToken =
    mediaTicket && mediaTicket.entryId === entryId ? mediaTicket.token : null;
  const mediaMintFailed = mediaTicketErrorFor === entryId;
  const needsMediaTicket = !!detail && typeof api.getMediaTicket === 'function';
  const videoSrc = deleted
    ? null
    : detail
      ? needsMediaTicket
        ? mediaToken
          ? api.mediaUrl(entryId, serverSegments ? currentSeq : 0, mediaToken)
          : null
        : api.mediaUrl(entryId, serverSegments ? currentSeq : 0)
      : localVideoUrl;

  const playVideo = (video: HTMLVideoElement | null) => {
    if (!video) return;
    try {
      const played = video.play?.() as unknown;
      if (played && typeof (played as Promise<void>).catch === 'function') {
        void (played as Promise<void>).catch(() => undefined);
      }
    } catch {
      // Playback is best-effort; seeking itself is the contract.
    }
  };

  const seekTo = (globalSeconds: number) => {
    const video = videoRef.current;
    if (!video) return;
    if (!serverSegments) {
      try {
        video.currentTime = globalSeconds;
      } catch {
        // Best-effort in tests/embeds.
      }
      playVideo(video);
      return;
    }
    // Map the global timestamp through cumulative segment durations.
    let offset = Math.max(0, globalSeconds);
    let targetSeq = serverSegments[serverSegments.length - 1].seq;
    let accumulated = 0;
    for (const segment of serverSegments) {
      const duration = Math.max(0, segment.durationSec || 0);
      if (offset < accumulated + duration || segment === serverSegments[serverSegments.length - 1]) {
        targetSeq = segment.seq;
        offset = Math.max(0, globalSeconds - accumulated);
        break;
      }
      accumulated += duration;
    }
    pendingSeekRef.current = offset;
    pendingPlayRef.current = true;
    if (targetSeq !== currentSeq) {
      setCurrentSeq(targetSeq);
    }
    try {
      video.currentTime = offset;
    } catch {
      // Applied again on loadedmetadata once the new segment loads.
    }
    playVideo(video);
  };

  const handleEnded = () => {
    if (!serverSegments) return;
    const index = serverSegments.findIndex((s) => s.seq === currentSeq);
    if (index < 0 || index >= serverSegments.length - 1) return;
    pendingSeekRef.current = 0;
    pendingPlayRef.current = true;
    setCurrentSeq(serverSegments[index + 1].seq);
  };

  const handleLoadedMetadata = () => {
    const video = videoRef.current;
    if (!video) return;
    if (pendingSeekRef.current !== null) {
      try {
        video.currentTime = pendingSeekRef.current;
      } catch {
        // Best-effort; the immediate seek in seekTo already applied.
      }
      pendingSeekRef.current = null;
    }
    if (pendingPlayRef.current) {
      pendingPlayRef.current = false;
      playVideo(video);
    }
  };

  const handleDelete = async () => {
    setDeleteError(null);
    // Server first: only a confirmed server delete may claim the entry is
    // deleted. On failure the entry stays shown and the delete is queued
    // durably for retry on the next load/sync.
    try {
      await api.deleteSession(entryId);
    } catch {
      enqueuePendingDelete(entryId);
      setDeletePending(true);
      setDeleteError('Delete pending — will retry when reconnected');
      setConfirmingDelete(false);
      return;
    }
    removePendingDelete(entryId);
    setDeletePending(false);
    try {
      if (typeof vault.deleteSession === 'function') {
        await vault.deleteSession(entryId);
      }
    } catch (err) {
      setDeleteError(
        err instanceof Error
          ? err.message
          : 'Server copy deleted, but the on-device copy could not be removed.',
      );
      return;
    }
    setDeleted(true);
    setConfirmingDelete(false);
    props.onDeleted?.(entryId);
  };

  if (loading) {
    return (
      <main className="mx-auto flex min-h-[40vh] w-full max-w-3xl flex-col items-center justify-center px-6">
        <div className="flex gap-1.5">
          <span className="typing-dot" />
          <span className="typing-dot" style={{ animationDelay: '150ms' }} />
          <span className="typing-dot" style={{ animationDelay: '300ms' }} />
        </div>
        <span className="sr-only">Loading entry…</span>
      </main>
    );
  }

  return (
    <main className="mx-auto w-full max-w-3xl px-4 py-6">
      <div className="mb-4 flex flex-wrap items-center gap-2">
        <StateBadge state={syncState} deletedAt={deletedAt} />
        <TranscriptDot status={transcriptStatus} />
        <span className="text-xs text-[var(--muted)]">
          {capturedAt ? new Date(capturedAt).toLocaleString() : ''}
        </span>
      </div>

      {loadError ? (
        <p role="alert" className="mb-4 rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2 text-sm text-red-700 dark:text-red-300">
          {loadError}
        </p>
      ) : null}

      {deletePending && !deleted ? (
        <p role="status" className="mb-4 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm text-amber-800 dark:text-amber-200">
          Delete pending — will retry when reconnected
        </p>
      ) : null}

      {deleted ? (
        <p role="status" className="mb-4 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm text-amber-800 dark:text-amber-200">
          Entry deleted on this device. Its backup and YouTube copies are removed within 7 days —
          until then the entry is marked below.
        </p>
      ) : videoSrc ? (
        <video
          ref={videoRef}
          data-testid="entry-video"
          src={videoSrc}
          controls
          playsInline
          preload="metadata"
          onEnded={handleEnded}
          onLoadedMetadata={handleLoadedMetadata}
          className="aspect-video w-full rounded-2xl bg-black"
        />
      ) : (
        <div className="flex aspect-video w-full items-center justify-center rounded-2xl bg-black text-sm text-white/70">
          {mediaMintFailed
            ? 'No playable media on this device yet — could not load a playback ticket from the server.'
            : 'No playable media on this device yet'}
        </div>
      )}

      <div className="mt-4 flex flex-wrap gap-x-4 gap-y-1 text-sm text-[var(--muted)]">
        {promptText ? <span>Prompt: {promptText}</span> : null}
        {energy !== null ? <span>Energy {energy}/10</span> : null}
        {mood !== null ? <span>Mood {mood}/5</span> : null}
      </div>

      <section aria-label="Summary" className="mt-5">
        <h2 className="text-sm font-semibold text-[var(--foreground)]">Summary</h2>
        {summary ? (
          <div className="mt-2 space-y-2 text-sm text-[var(--foreground)]">
            {summary.text ? <p>{summary.text}</p> : null}
            {summary.facts.length > 0 ? (
              <ul className="list-disc space-y-1 pl-5">
                {summary.facts.map((fact, index) => (
                  <li key={`${fact}-${index}`}>{fact}</li>
                ))}
              </ul>
            ) : null}
            {summary.openLoops.length > 0 ? (
              <div>
                <p className="font-medium">Open loops</p>
                <ul className="mt-1 list-disc space-y-1 pl-5">
                  {summary.openLoops.map((loop, index) => (
                    <li key={`${loop}-${index}`}>{loop}</li>
                  ))}
                </ul>
              </div>
            ) : null}
            {summary.verbatimQuote ? (
              <blockquote className="border-l-2 border-[var(--card-border)] pl-3 italic">
                “{summary.verbatimQuote}”
              </blockquote>
            ) : null}
            {summary.moodLanguage ? <p className="text-[var(--muted)]">{summary.moodLanguage}</p> : null}
          </div>
        ) : summaryText ? (
          <p className="mt-2 text-sm text-[var(--foreground)]">{summaryText}</p>
        ) : detail?.summaryStatus === 'pending' ? (
          <p className="mt-2 text-sm text-[var(--muted)]">Summary pending</p>
        ) : (
          <p className="mt-2 text-sm text-[var(--muted)]">No summary yet</p>
        )}
      </section>

      <section aria-label="Transcript" className="mt-5">
        <h2 className="text-sm font-semibold text-[var(--foreground)]">Transcript</h2>
        {detail && detail.transcriptWords.length > 0 ? (
          <p className="mt-2 text-sm leading-relaxed text-[var(--foreground)]">
            {detail.transcriptWords.map((word, index) => (
              <span key={`${word.start}-${index}`}>
                <button
                  type="button"
                  onClick={() => seekTo(word.start)}
                  title={`Seek to ${formatTimestamp(word.start)}`}
                  aria-label={`${word.text} (${formatTimestamp(word.start)})`}
                  className="rounded px-0.5 hover:bg-potato-500/15"
                >
                  {word.text}
                </button>{' '}
              </span>
            ))}
          </p>
        ) : detail?.transcriptText ? (
          <p className="mt-2 whitespace-pre-wrap text-sm text-[var(--foreground)]">
            {detail.transcriptText}
          </p>
        ) : (
          <p className="mt-2 text-sm text-[var(--muted)]">Transcript pending</p>
        )}
      </section>

      {crisisFlag && !deleted ? (
        <section
          aria-label="Support resources"
          className="mt-6 rounded-xl border border-amber-500/50 bg-amber-500/10 px-4 py-4"
        >
          <h2 className="text-sm font-semibold text-amber-900 dark:text-amber-100">
            Support resources
          </h2>
          <p className="mt-2 text-sm text-amber-900 dark:text-amber-100">
            {detail?.crisisResources || CRISIS_RESOURCES_TEXT}
          </p>
        </section>
      ) : null}

      {!deleted ? (
        <section aria-label="Entry actions" className="mt-8 border-t border-[var(--card-border)] pt-4">
          {!confirmingDelete ? (
            <button
              type="button"
              onClick={() => setConfirmingDelete(true)}
              className="btn-secondary px-4 py-2 text-sm text-red-700 dark:text-red-300"
            >
              Delete entry
            </button>
          ) : (
            <div role="dialog" aria-label="Confirm delete">
              <p className="text-sm text-[var(--foreground)]">
                Delete this entry everywhere? It is removed from this device and the server
                immediately, and also removed from backup and YouTube within 7 days. Until the
                backup purge lands it shows as deletion pending backup purge.
              </p>
              {deleteError ? (
                <p role="alert" className="mt-2 text-sm text-red-600 dark:text-red-300">
                  {deleteError}
                </p>
              ) : null}
              <div className="mt-3 flex gap-2">
                <button
                  type="button"
                  onClick={() => void handleDelete()}
                  className="rounded-full bg-red-600 px-4 py-2 text-sm font-semibold text-white"
                >
                  Delete permanently
                </button>
                <button
                  type="button"
                  onClick={() => setConfirmingDelete(false)}
                  className="btn-secondary px-4 py-2 text-sm"
                >
                  Keep entry
                </button>
              </div>
            </div>
          )}
        </section>
      ) : (
        <p className="mt-6">
          <Link href="/journal" className="btn-secondary px-4 py-2 text-sm">
            Back to journal
          </Link>
        </p>
      )}
    </main>
  );
}
