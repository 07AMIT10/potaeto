'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import {
  JournalList,
  OnThisDaySection,
  mergeJournalEntries,
  type JournalListEntry,
} from '@/modules/journal/components/JournalList';
import { JournalSettingsPanel } from '@/modules/journal/components/JournalSettings';
import { JournalApi } from '@/modules/journal/lib/api';
import { exportSessionForDevice } from '@/modules/journal/lib/export';
import type { JournalServerSession, JournalSessionRecord } from '@/modules/journal/lib/types';
import { drainPendingDeletes } from '@/modules/journal/lib/pendingDeletes';
import { drainPendingLiveBubbles } from '@/modules/journal/lib/liveBubble';
import { JournalUploader } from '@/modules/journal/lib/uploader';
import { selectJournalVault } from '@/modules/journal/lib/vault-facade';

/** Today's calendar date on this device (`YYYY-MM-DD`, device timezone). */
function localTodayIso(now: Date = new Date()): string {
  const pad = (value: number) => String(value).padStart(2, '0');
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
}

function JournalPageContent() {
  const [vault] = useState(() => selectJournalVault());
  const [api] = useState(() => new JournalApi());
  const [localSessions, setLocalSessions] = useState<JournalSessionRecord[]>([]);
  const [entries, setEntries] = useState<JournalListEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [serverNotice, setServerNotice] = useState<string | null>(null);
  const [query, setQuery] = useState('');
  const [searching, setSearching] = useState(false);
  const [searchNotice, setSearchNotice] = useState<string | null>(null);
  const [onThisDay, setOnThisDay] = useState<JournalServerSession[]>([]);
  const [exportingEntryId, setExportingEntryId] = useState<string | null>(null);
  const [exportNotice, setExportNotice] = useState<{
    kind: 'status' | 'alert';
    text: string;
  } | null>(null);
  const queryRef = useRef('');
  useEffect(() => {
    queryRef.current = query;
  }, [query]);

  // Cross-origin thumbnails: the phone WebView <img> can send neither
  // bearer nor cookie, so list thumbnails use a minted entry ticket
  // (same ticket as segment playback). Stable callbacks so the list
  // mints once per loaded entry set, not per render.
  const mintThumbnailTicket = useCallback(
    (entryId: string) =>
      typeof api.getMediaTicket === 'function'
        ? api.getMediaTicket(entryId).then((ticket) => ticket.token || null)
        : Promise.resolve(null),
    [api],
  );
  const thumbnailUrlFor = useCallback(
    (entryId: string, token?: string) =>
      typeof api.thumbnailUrl === 'function'
        ? api.thumbnailUrl(entryId, token)
        : `/v1/journal/sessions/${encodeURIComponent(entryId)}/thumbnail${token ? `?t=${encodeURIComponent(token)}` : ''}`,
    [api],
  );

  useEffect(() => {
    let cancelled = false;
    const attemptPendingDeletes = async (): Promise<string[]> => {
      try {
        const drainedIds = await drainPendingDeletes(api);
        for (const drainedId of drainedIds) {
          try {
            if (typeof vault.deleteSession === 'function') {
              await vault.deleteSession(drainedId);
            }
          } catch {
            // Server copy is gone; a stale local copy re-lists harmlessly.
          }
        }
        return drainedIds;
      } catch {
        return [];
      }
    };
    (async () => {
      let local: JournalSessionRecord[] = [];
      try {
        local = await vault.listSessions();
      } catch {
        local = [];
      }
      if (!cancelled) setLocalSessions(local);

      let server: JournalServerSession[] = [];
      let serverReached = false;
      try {
        server = await api.listSessions();
        serverReached = true;
      } catch {
        server = [];
        if (!cancelled) {
          setServerNotice(
            'Server unreachable — showing entries held on this device only.',
          );
        }
      }
      // Retry any durably queued deletes on load (server reachable here).
      if (!cancelled && serverReached) {
        const drainedIds = await attemptPendingDeletes();
        if (drainedIds.length > 0 && !cancelled) {
          try {
            local = await vault.listSessions();
            if (!cancelled) setLocalSessions(local);
          } catch {
            // Keep the already-loaded local list.
          }
        }
      }
      if (!cancelled) {
        setEntries(mergeJournalEntries(local, server));
        setLoading(false);
      }

      // Background sync attempt; failures keep entries safely on-device.
      void new JournalUploader({ vault, api })
        .syncAll()
        .catch(() => undefined)
        .then(async () => {
          if (cancelled) return;
          // A successful sync is the other drain trigger for queued deletes.
          await attemptPendingDeletes();
          if (cancelled) return;
          try {
            const freshLocal = await vault.listSessions();
            if (cancelled) return;
            setLocalSessions(freshLocal);
            let freshServer: JournalServerSession[] = [];
            try {
              freshServer = await api.listSessions();
            } catch {
              freshServer = server;
            }
            if (!cancelled && !queryRef.current.trim()) {
              setEntries(mergeJournalEntries(freshLocal, freshServer));
            }
            // Drain bubbles persisted at stop for entries that are now
            // server_verified (syncAll above completed them, so the POST
            // always follows entry completion). Unverified entries stay
            // queued; a failed POST stays queued for the next drain.
            if (!cancelled && typeof api.postLiveBubbles === 'function') {
              const verifiedEntryIds = new Set<string>();
              for (const local of freshLocal) {
                if (local.syncState === 'server_verified') {
                  verifiedEntryIds.add(local.entryId ?? local.id);
                  verifiedEntryIds.add(local.id);
                }
              }
              for (const row of freshServer) {
                if (row.state === 'server_verified') {
                  if (row.entryId) verifiedEntryIds.add(row.entryId);
                  if (row.id) verifiedEntryIds.add(row.id);
                  if (row.sessionId) verifiedEntryIds.add(row.sessionId);
                }
              }
              if (verifiedEntryIds.size > 0) {
                await drainPendingLiveBubbles(verifiedEntryIds, (entryId, bubbles) =>
                  api.postLiveBubbles(entryId, bubbles),
                );
              }
            }
          } catch {
            // Keep the already-rendered list.
          }
        });
    })();
    return () => {
      cancelled = true;
    };
  }, [api, vault]);

  // On-this-day resurfacing is optional: a failed fetch simply omits the
  // section (the offline notice above already covers server trouble).
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        if (typeof api.onThisDay !== 'function') return;
        const rows = await api.onThisDay(localTodayIso());
        if (!cancelled) setOnThisDay(rows);
      } catch {
        if (!cancelled) setOnThisDay([]);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [api]);

  const handleExportEntry = async (entry: JournalListEntry) => {
    setExportingEntryId(entry.id);
    setExportNotice(null);
    try {
      const result = await exportSessionForDevice(vault, entry.id);
      if (result.kind === 'native') {
        // Android: the bundle lands in app-private storage; surface the
        // returned path with copy instructions (movement has no file
        // export surfacing to follow).
        setExportNotice({
          kind: 'status',
          text:
            `Exported to ${result.path} — copy that folder off this phone to keep the backup. ` +
            'The manifest inside records each segment SHA-256, so the copy can be verified.',
        });
      } else {
        const missing =
          result.missingSeqs.length > 0
            ? ` ${result.missingSeqs.length} segment(s) already cleared from this device are listed as missing in the manifest.`
            : '';
        setExportNotice({
          kind: 'status',
          text:
            `Downloaded ${result.fileNames.length} files (${result.segmentCount} segment${result.segmentCount === 1 ? '' : 's'} + manifest). ` +
            `Keep them together — the manifest records each segment's SHA-256.${missing}`,
        });
      }
    } catch (err) {
      setExportNotice({
        kind: 'alert',
        text: err instanceof Error ? err.message : 'Export failed.',
      });
    } finally {
      setExportingEntryId(null);
    }
  };

  const handleSearch = async () => {
    const q = query.trim();
    if (!q) return;
    setSearching(true);
    setSearchNotice(null);
    try {
      const results = await api.searchSessions(q);
      setEntries(mergeJournalEntries(localSessions, results));
    } catch (err) {
      setSearchNotice(
        err instanceof Error ? err.message : 'Search failed — the server may be unreachable.',
      );
    } finally {
      setSearching(false);
    }
  };

  const handleClearSearch = () => {
    setQuery('');
    setSearchNotice(null);
    setEntries(mergeJournalEntries(localSessions, []));
    void (async () => {
      try {
        const server = await api.listSessions();
        setEntries(mergeJournalEntries(localSessions, server));
      } catch {
        // Offline: local entries remain.
      }
    })();
  };

  return (
    <main className="min-h-screen flex flex-col max-w-3xl mx-auto w-full px-3 sm:px-6 py-4 sm:py-6 pt-safe pb-safe">
      <nav className="flex flex-wrap items-center justify-between gap-x-3 gap-y-2 pb-3 mb-3 border-b border-[var(--card-border)]">
        <div className="flex min-w-0 items-center gap-2 whitespace-nowrap">
          <Link
            href="/"
            className="text-base font-bold text-potato-600 hover:text-potato-700 transition-colors flex items-center gap-1.5"
          >
            <span>🥔</span>
            <span>Potaeto</span>
          </Link>
          <span className="text-[var(--muted)]">/</span>
          <h1 className="text-base font-semibold text-[var(--foreground)]">Journal</h1>
        </div>
        <Link href="/journal/record" className="btn-primary text-xs px-3 py-1.5">
          🎙️ Record
        </Link>
      </nav>

      {serverNotice ? (
        <p role="status" className="mb-3 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm text-amber-800 dark:text-amber-200">
          {serverNotice}
        </p>
      ) : null}

      <form
        className="mb-4 flex gap-2"
        onSubmit={(event) => {
          event.preventDefault();
          void handleSearch();
        }}
      >
        <input
          type="search"
          aria-label="Search journal"
          placeholder="Search transcripts and summaries…"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          className="min-w-0 flex-1 rounded-lg border border-[var(--card-border)] bg-transparent px-3 py-2 text-sm text-[var(--foreground)]"
        />
        <button type="submit" disabled={searching} className="btn-secondary px-4 py-2 text-sm disabled:opacity-50">
          {searching ? 'Searching…' : 'Search'}
        </button>
        {query ? (
          <button type="button" onClick={handleClearSearch} className="btn-ghost px-3 py-2 text-sm">
            Clear
          </button>
        ) : null}
      </form>
      {searchNotice ? (
        <p role="alert" className="mb-4 text-sm text-red-600 dark:text-red-300">
          {searchNotice}
        </p>
      ) : null}
      {exportNotice ? (
        <p
          role={exportNotice.kind === 'alert' ? 'alert' : 'status'}
          className={
            exportNotice.kind === 'alert'
              ? 'mb-4 text-sm text-red-600 dark:text-red-300'
              : 'mb-4 rounded-lg border border-[var(--card-border)] bg-[var(--card)] px-3 py-2 text-sm text-[var(--foreground)]'
          }
        >
          {exportNotice.text}
        </p>
      ) : null}

      <OnThisDaySection
        entries={onThisDay}
        mediaUrlFor={
          typeof api.mediaUrl === 'function'
            ? (entryId, seq) => api.mediaUrl(entryId, seq)
            : undefined
        }
        mintThumbnailTicket={
          typeof api.getMediaTicket === 'function' ? mintThumbnailTicket : undefined
        }
        thumbnailUrlFor={
          typeof api.thumbnailUrl === 'function' ? thumbnailUrlFor : undefined
        }
      />

      {loading ? (
        <div className="flex justify-center py-16" aria-label="Loading journal">
          <div className="flex gap-1.5">
            <span className="typing-dot" />
            <span className="typing-dot" style={{ animationDelay: '150ms' }} />
            <span className="typing-dot" style={{ animationDelay: '300ms' }} />
          </div>
          <span className="sr-only">Loading journal…</span>
        </div>
      ) : (
        <JournalList
          entries={entries}
          onExportEntry={(entry) => void handleExportEntry(entry)}
          exportingEntryId={exportingEntryId}
          mintThumbnailTicket={
            typeof api.getMediaTicket === 'function' ? mintThumbnailTicket : undefined
          }
          thumbnailUrlFor={
            typeof api.thumbnailUrl === 'function' ? thumbnailUrlFor : undefined
          }
        />
      )}

      <div className="mt-10">
        <JournalSettingsPanel api={api} vault={vault} />
      </div>

      <footer className="mt-12 text-center py-6 text-xs text-[var(--muted)] border-t border-[var(--card-border)]">
        Potaeto Journal &middot; Entries live on this device until they are server-verified
      </footer>
    </main>
  );
}

export default function JournalPage() {
  return <JournalPageContent />;
}
