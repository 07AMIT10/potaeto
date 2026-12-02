'use client';

import Link from 'next/link';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { CoreProvider, useCore } from '@/components/providers/CoreProvider';
import { CandidateCard } from '@/components/patterns/CandidateCard';
import { EpisodeRow } from '@/components/patterns/EpisodeRow';
import { PatternCard } from '@/components/patterns/PatternCard';
import { PatternDetail } from '@/components/patterns/PatternDetail';
import { CoreError } from '@/lib/core/client';
import type {
  AwarenessConfig,
  EpisodeInfo,
  PatternCandidate,
  PatternDetail as PatternDetailData,
  PatternInfo,
} from '@/lib/core/types';

const FILTERS = ['all', 'room', 'system', 'unnamed', 'ignored'] as const;
type Filter = (typeof FILTERS)[number];

const FILTER_LABEL: Record<Filter, string> = {
  all: 'All',
  room: 'Room',
  system: 'System',
  unnamed: 'Unnamed',
  ignored: 'Ignored',
};

const CACHE_KEY = 'potaeto_patterns_cache';
const EPISODE_LIMIT = 50;

interface Snapshot {
  candidates: PatternCandidate[];
  patterns: PatternInfo[];
  episodes: EpisodeInfo[];
  savedAt: number;
}

function validItems<T>(items: unknown[]): T[] {
  return items.filter(
    (item): item is T =>
      typeof item === 'object' &&
      item !== null &&
      typeof (item as { id?: unknown }).id === 'string',
  );
}

function readCache(): Snapshot | null {
  if (typeof window === 'undefined') return null;
  try {
    const raw = window.localStorage.getItem(CACHE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<Snapshot>;
    if (!Array.isArray(parsed.candidates) || !Array.isArray(parsed.patterns) || !Array.isArray(parsed.episodes)) {
      return null;
    }
    return {
      candidates: validItems<PatternCandidate>(parsed.candidates),
      patterns: validItems<PatternInfo>(parsed.patterns),
      episodes: validItems<EpisodeInfo>(parsed.episodes),
      savedAt: typeof parsed.savedAt === 'number' ? parsed.savedAt : Date.now(),
    };
  } catch {
    return null;
  }
}

function writeCache(snapshot: Snapshot): void {
  if (typeof window === 'undefined') return;
  try {
    window.localStorage.setItem(CACHE_KEY, JSON.stringify(snapshot));
  } catch {
    // Storage can be full or restricted; the in-memory list still works.
  }
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : 'Something went wrong';
}

/** `22:00-08:00` reads better as `22:00–08:00` in the subtitle. */
function quietHoursLabel(quietHours: string): string {
  const trimmed = quietHours.trim();
  return trimmed ? `quiet ${trimmed.replace('-', '–')}` : 'quiet hours off';
}

function awarenessSubtitle(config: AwarenessConfig): string {
  const notes = `${config.maxNotesPerDay} ${config.maxNotesPerDay === 1 ? 'note' : 'notes'}/day`;
  return `Awareness on · ${config.timezone} · ${notes} · ${quietHoursLabel(config.quietHours)}`;
}

function scopeMatches(scope: string, filter: Filter): boolean {
  if (filter === 'room') return scope === 'room';
  if (filter === 'system') return scope === 'system' || scope === 'host';
  return true;
}

export function PatternsPageContent() {
  const { client, online } = useCore();

  const [candidates, setCandidates] = useState<PatternCandidate[]>([]);
  const [patterns, setPatterns] = useState<PatternInfo[]>([]);
  const [episodes, setEpisodes] = useState<EpisodeInfo[]>([]);
  const [config, setConfig] = useState<AwarenessConfig | null>(null);
  const [configUnavailable, setConfigUnavailable] = useState(false);
  const [configDisabled, setConfigDisabled] = useState(false);
  const [loadedAt, setLoadedAt] = useState<number | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [staleNote, setStaleNote] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionMessage, setActionMessage] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [filter, setFilter] = useState<Filter>('all');

  const [detailOpenId, setDetailOpenId] = useState<string | null>(null);
  const [detail, setDetail] = useState<PatternDetailData | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);

  const hasDataRef = useRef(false);
  const loadedAtRef = useRef<number | null>(null);

  const load = useCallback(async () => {
    setConfigUnavailable(false);
    setConfigDisabled(false);
    setError(null);

    // Check server capabilities before touching the catalogue. An older core
    // has no /v1/awareness/config route, so a 404 becomes a clear explanation
    // instead of three failing pattern requests.
    let serverConfig: AwarenessConfig | null = null;
    try {
      serverConfig = await client.getAwarenessConfig();
      setConfig(serverConfig);
    } catch (err) {
      if (err instanceof CoreError && (err.status === 404 || err.status === 405)) {
        setConfig(null);
        setConfigUnavailable(true);
        setStaleNote(null);
        setLoading(false);
        setRefreshing(false);
        return;
      }
      // A network failure leaves capability unknown; fall through to the
      // existing loader so cached lists and the offline note still work.
    }

    if (serverConfig && !serverConfig.enabled) {
      setConfigDisabled(true);
      setStaleNote(null);
      setLoading(false);
      setRefreshing(false);
      return;
    }

    if (!hasDataRef.current) {
      const cached = readCache();
      if (cached) {
        setCandidates(cached.candidates);
        setPatterns(cached.patterns);
        setEpisodes(cached.episodes);
        setLoadedAt(cached.savedAt);
        loadedAtRef.current = cached.savedAt;
        hasDataRef.current = true;
      } else {
        setLoading(true);
      }
    }
    if (hasDataRef.current) setRefreshing(true);
    try {
      const [nextCandidates, nextPatterns, nextEpisodes] = await Promise.all([
        client.getCandidates(),
        client.listPatterns(),
        client.getEpisodes({ limit: EPISODE_LIMIT }),
      ]);
      setCandidates(nextCandidates);
      setPatterns(nextPatterns);
      setEpisodes(nextEpisodes);
      const savedAt = Date.now();
      setLoadedAt(savedAt);
      loadedAtRef.current = savedAt;
      hasDataRef.current = true;
      writeCache({ candidates: nextCandidates, patterns: nextPatterns, episodes: nextEpisodes, savedAt });
      setError(null);
      setStaleNote(null);
    } catch (err) {
      if (hasDataRef.current) {
        const since = loadedAtRef.current;
        setStaleNote(
          `Could not refresh. Showing the last loaded patterns${
            since ? ` from ${new Date(since).toLocaleString()}` : ''
          }.`,
        );
      } else {
        const cached = readCache();
        if (cached) {
          setCandidates(cached.candidates);
          setPatterns(cached.patterns);
          setEpisodes(cached.episodes);
          setLoadedAt(cached.savedAt);
          loadedAtRef.current = cached.savedAt;
          hasDataRef.current = true;
          setStaleNote(
            `Could not reach the core. Showing the last saved patterns from ${new Date(
              cached.savedAt,
            ).toLocaleString()}.`,
          );
        } else {
          setError(errorMessage(err));
        }
      }
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  }, [client]);

  useEffect(() => {
    void load();
  }, [load]);

  const loadDetail = useCallback(
    async (id: string) => {
      setDetailOpenId(id);
      setDetail(null);
      setDetailError(null);
      setDetailLoading(true);
      try {
        setDetail(await client.getPattern(id));
      } catch (err) {
        setDetailError(errorMessage(err));
      } finally {
        setDetailLoading(false);
      }
    },
    [client],
  );

  const closeDetail = useCallback(() => {
    setDetailOpenId(null);
    setDetail(null);
    setDetailError(null);
  }, []);

  const runAction = async (doneMessage: string, action: () => Promise<void>) => {
    setActionError(null);
    setActionMessage(null);
    setBusy(true);
    try {
      await action();
      setActionMessage(doneMessage);
    } catch (err) {
      setActionError(
        `${errorMessage(err)}${online ? '' : ' You are offline, so that correction was not saved.'}`,
      );
    } finally {
      setBusy(false);
    }
  };

  const nameCandidate = async (id: string, name: string) => {
    setActionError(null);
    setActionMessage(null);
    setBusy(true);
    try {
      await client.namePattern(id, { name });
      await load();
      setActionMessage('Pattern named.');
    } catch (err) {
      setActionError(
        `${errorMessage(err)}${online ? '' : ' You are offline, so that correction was not saved.'}`,
      );
      // Let CandidateCard keep the typed name when the save fails.
      throw err;
    } finally {
      setBusy(false);
    }
  };

  const ignoreCandidate = (id: string) =>
    runAction('Pattern ignored.', async () => {
      await client.updatePattern(id, { status: 'ignored' });
      await load();
    });

  const patternStatusFor = (id: string): string | null =>
    (detail?.pattern.id === id ? detail.pattern.status : null) ??
    patterns.find((pattern) => pattern.id === id)?.status ??
    candidates.find((candidate) => candidate.id === id)?.status ??
    null;

  const renamePattern = (id: string, name: string) =>
    runAction('Name saved.', async () => {
      // Naming a candidate promotes it; an already-tracked pattern is renamed.
      if (patternStatusFor(id) === 'candidate') {
        await client.namePattern(id, { name });
      } else {
        await client.updatePattern(id, { name });
      }
      await load();
      if (detail?.pattern.id === id) await loadDetail(id);
    });

  const setPaused = (id: string, paused: boolean) =>
    runAction(paused ? 'Pattern paused.' : 'Pattern resumed.', async () => {
      await client.updatePattern(id, { status: paused ? 'paused' : 'named' });
      await load();
      if (detail?.pattern.id === id) await loadDetail(id);
    });

  const mergePattern = (id: string, otherId: string) =>
    runAction('Patterns merged.', async () => {
      await client.mergePatterns(id, otherId);
      if (detail?.pattern.id === otherId) {
        closeDetail();
      }
      await load();
      if (detail?.pattern.id === id) await loadDetail(id);
    });

  const deletePattern = (id: string) =>
    runAction('Pattern deleted.', async () => {
      await client.deletePattern(id);
      if (detailOpenId === id) closeDetail();
      await load();
    });

  const findPatternId = (episodeId: string): string | null =>
    episodes.find((episode) => episode.id === episodeId)?.patternId ??
    detail?.occurrences.find((episode) => episode.id === episodeId)?.patternId ??
    null;

  const feedback = (episodeId: string, verdict: 'confirmed' | 'rejected') => {
    const patternId = findPatternId(episodeId);
    if (!patternId) {
      setActionError('This occurrence is not linked to a pattern yet, so that correction was not saved.');
      return;
    }
    return runAction(verdict === 'confirmed' ? 'Confirmation saved.' : 'Rejection saved.', async () => {
      await client.recordPatternFeedback(patternId, episodeId, verdict);
      await load();
      if (detail?.pattern.id === patternId) await loadDetail(patternId);
    });
  };

  const nameEpisode = (episode: EpisodeInfo) => {
    // One-off occurrences have no pattern to name; only linked episodes can
    // open the naming drawer.
    if (!episode.patternId) return;
    void loadDetail(episode.patternId);
  };

  const candidateIds = useMemo(() => new Set(candidates.map((candidate) => candidate.id)), [candidates]);
  const known = useMemo(
    () =>
      patterns.filter(
        (pattern) =>
          !candidateIds.has(pattern.id) &&
          (pattern.status === 'named' || pattern.status === 'paused'),
      ),
    [patterns, candidateIds],
  );
  const ignored = useMemo(
    () => patterns.filter((pattern) => pattern.status === 'ignored'),
    [patterns],
  );
  const patternNames = useMemo(() => {
    const names = new Map<string, string | null>();
    for (const pattern of [...patterns, ...candidates]) names.set(pattern.id, pattern.name);
    return names;
  }, [patterns, candidates]);

  const visibleCandidates =
    filter === 'all' || filter === 'room' || filter === 'system' || filter === 'unnamed'
      ? candidates.filter((candidate) => scopeMatches(candidate.scope, filter))
      : [];
  const visibleKnown =
    filter === 'all' || filter === 'room' || filter === 'system'
      ? known.filter((pattern) => scopeMatches(pattern.scope, filter))
      : [];
  const visibleIgnored = filter === 'ignored' ? ignored : [];
  const visibleEpisodes =
    filter === 'all' || filter === 'room' || filter === 'system'
      ? episodes.filter((episode) => scopeMatches(episode.scope, filter))
      : [];

  const showCandidates = filter !== 'ignored';
  const showKnown = filter === 'all' || filter === 'room' || filter === 'system';
  const showEpisodes = showKnown;

  const settled = (!loading || loadedAt !== null) && !(error !== null && loadedAt === null);
  const blocked = configUnavailable || configDisabled;
  const completelyEmpty =
    settled &&
    !blocked &&
    !error &&
    candidates.length === 0 &&
    known.length === 0 &&
    ignored.length === 0 &&
    episodes.length === 0;
  const insufficientData =
    settled &&
    episodes.length > 0 &&
    candidates.length === 0 &&
    known.length === 0 &&
    ignored.length === 0 &&
    episodes.every((episode) => episode.quality < 0.4);

  return (
    <main
      className="min-h-screen flex flex-col max-w-5xl mx-auto w-full px-3 sm:px-6 py-4 sm:py-8 pt-safe pb-safe"
      data-testid="patterns-page"
    >
      <nav className="flex items-center justify-between pb-4 sm:pb-6 mb-4 sm:mb-6 border-b border-[var(--card-border)]">
        <div className="flex items-center gap-3">
          <Link
            href="/"
            className="text-lg font-bold text-potato-600 hover:text-potato-700 transition-colors flex items-center gap-1.5"
          >
            <span>🥔</span>
            <span>Potaeto</span>
          </Link>
          <span className="text-[var(--muted)]">/</span>
          <h1 className="text-lg font-semibold text-[var(--foreground)]">Patterns</h1>
        </div>

        <div className="flex items-center gap-2">
          <Link href="/chat" className="btn-secondary text-xs px-3.5 py-2">
            💬 Chat
          </Link>
          <Link href="/" className="btn-ghost text-xs px-3 py-2">
            Home
          </Link>
        </div>
      </nav>

      <header className="flex flex-col sm:flex-row sm:items-end justify-between gap-3 mb-5">
        <div className="space-y-1">
          <h2 className="page-title text-[var(--foreground)]">Patterns</h2>
          <p className="text-sm text-[var(--muted)] max-w-xl">
            Notice what repeats at home. Potaeto watches quietly; name it when it looks right, correct it
            when it doesn&apos;t.
          </p>
        </div>
        <button
          type="button"
          className="btn-secondary text-xs px-3.5 py-2 self-start sm:self-auto"
          onClick={() => void load()}
          disabled={loading || refreshing}
        >
          <span className={loading || refreshing ? 'animate-spin' : ''} aria-hidden>
            🔄
          </span>
          {refreshing ? 'Refreshing…' : 'Refresh'}
        </button>
      </header>

      {config?.enabled && (
        <p className="mb-4 text-xs text-[var(--muted)]" data-testid="awareness-subtitle">
          {awarenessSubtitle(config)}
        </p>
      )}

      {configUnavailable && (
        <div
          className="card p-6 space-y-3 text-center"
          data-testid="patterns-unavailable"
          role="status"
        >
          <p className="text-2xl" aria-hidden>
            🛰️
          </p>
          <p className="text-sm font-semibold text-[var(--foreground)]">
            Insights isn&apos;t available on this server.
          </p>
          <p className="text-xs text-[var(--muted)]">
            This server doesn&apos;t expose the Insights API. Point Potaeto at a newer server to see
            patterns here.
          </p>
          <p className="text-xs text-[var(--muted)]">
            Server settings live in Chat → ⋯ → Server.
          </p>
          <Link href="/chat" className="btn-primary text-xs px-4 py-2 inline-block">
            Go to Chat
          </Link>
        </div>
      )}

      {configDisabled && (
        <div
          className="card p-6 space-y-3 text-center"
          data-testid="patterns-disabled"
          role="status"
        >
          <p className="text-2xl" aria-hidden>
            💤
          </p>
          <p className="text-sm font-semibold text-[var(--foreground)]">
            Insights is disabled on this server.
          </p>
          <p className="text-xs text-[var(--muted)]">
            Awareness is switched off, so this server isn&apos;t collecting patterns. Turn it on in
            the server configuration to use this page.
          </p>
          <Link href="/chat" className="btn-primary text-xs px-4 py-2 inline-block">
            Go to Chat
          </Link>
        </div>
      )}

      {!blocked && (
        <>
      <div
        className="flex flex-wrap items-center gap-1.5 p-1 mb-4 rounded-xl bg-potato-100/50 dark:bg-potato-900/20 border border-[var(--card-border)]"
        role="group"
        aria-label="Filter patterns"
      >
        {FILTERS.map((option) => (
          <button
            key={option}
            type="button"
            aria-pressed={filter === option}
            onClick={() => setFilter(option)}
            className={`px-3 py-1.5 rounded-lg text-xs font-semibold transition-all ${
              filter === option
                ? 'bg-potato-500 text-white shadow-sm'
                : 'text-[var(--muted)] hover:text-[var(--foreground)]'
            }`}
          >
            {FILTER_LABEL[option]}
          </button>
        ))}
      </div>

      {(!online || staleNote) && (
        <div
          role="status"
          data-testid="patterns-offline-note"
          className="mb-4 p-3 rounded-xl text-xs bg-amber-50 dark:bg-amber-950/40 text-amber-800 dark:text-amber-200 border border-amber-200 dark:border-amber-800"
        >
          {online
            ? staleNote
            : "You're offline. Showing the last loaded list; changes can't be saved until you reconnect."}
        </div>
      )}

      {actionError && (
        <div
          role="alert"
          data-testid="patterns-action-error"
          className="mb-4 p-3 rounded-xl text-xs bg-red-50 dark:bg-red-950/40 text-red-800 dark:text-red-200 border border-red-200 dark:border-red-800"
        >
          {actionError}
        </div>
      )}

      {actionMessage && (
        <div
          role="status"
          data-testid="patterns-action-message"
          className="mb-4 p-3 rounded-xl text-xs bg-emerald-50 dark:bg-emerald-950/40 text-emerald-800 dark:text-emerald-200 border border-emerald-200 dark:border-emerald-800"
        >
          {actionMessage}
        </div>
      )}

      {error && loadedAt === null && (
        <div
          role="alert"
          data-testid="patterns-error"
          className="card p-6 space-y-3 text-center"
        >
          <p className="text-sm font-semibold text-[var(--foreground)]">Couldn&apos;t load patterns.</p>
          <p className="text-xs text-[var(--muted)]">{error}</p>
          <button type="button" className="btn-primary text-xs px-4 py-2" onClick={() => void load()}>
            Retry
          </button>
        </div>
      )}

      {loading && loadedAt === null && !error && (
        <div role="status" className="card p-6 text-center text-sm text-[var(--muted)]">
          Looking for patterns…
        </div>
      )}

      {completelyEmpty && (
        <div className="card p-8 text-center space-y-2" data-testid="patterns-empty">
          <p className="text-2xl" aria-hidden>
            🫥
          </p>
          <p className="text-sm font-semibold text-[var(--foreground)]">
            No patterns yet. Potaeto is watching; this usually takes a few days.
          </p>
          <p className="text-xs text-[var(--muted)]">
            Not enough history yet — patterns need a few days of data before they can be detected.
          </p>
        </div>
      )}

      {insufficientData && (
        <div
          className="mb-4 p-3 rounded-xl text-xs bg-sky-50 dark:bg-sky-950/40 text-sky-800 dark:text-sky-200 border border-sky-200 dark:border-sky-800"
          data-testid="patterns-insufficient"
        >
          Potaeto sees some activity but not enough clean history yet. A few more days of data should be
          enough to call something a pattern.
        </div>
      )}

      {settled && !completelyEmpty && (
        <div className="space-y-8">
          {showCandidates && (
            <section className="space-y-3" data-testid="section-candidates">
              <div className="flex items-baseline justify-between gap-2">
                <h2 className="section-title text-base text-[var(--foreground)]">Needs a name</h2>
                <span className="text-xs text-[var(--muted)]">{visibleCandidates.length}</span>
              </div>
              {visibleCandidates.length === 0 ? (
                <p className="text-xs text-[var(--muted)]">
                  {filter === 'unnamed'
                    ? 'No unnamed patterns right now.'
                    : 'Nothing unnamed waiting for a name.'}
                </p>
              ) : (
                <div className="space-y-3">
                  {visibleCandidates.map((candidate) => (
                    <CandidateCard
                      key={candidate.id}
                      pattern={candidate}
                      onName={nameCandidate}
                      onIgnore={ignoreCandidate}
                      busy={busy}
                    />
                  ))}
                </div>
              )}
            </section>
          )}

          {showKnown && (
            <section className="space-y-3" data-testid="section-known">
              <div className="flex items-baseline justify-between gap-2">
                <h2 className="section-title text-base text-[var(--foreground)]">Known patterns</h2>
                <span className="text-xs text-[var(--muted)]">{visibleKnown.length}</span>
              </div>
              {visibleKnown.length === 0 ? (
                <p className="text-xs text-[var(--muted)]">No named patterns yet.</p>
              ) : (
                <div className="space-y-3">
                  {visibleKnown.map((pattern) => (
                    <PatternCard
                      key={pattern.id}
                      pattern={pattern}
                      onRename={renamePattern}
                      onPause={setPaused}
                      onMerge={mergePattern}
                      onDelete={deletePattern}
                      onOpen={loadDetail}
                      mergeOptions={known}
                      busy={busy}
                    />
                  ))}
                </div>
              )}
            </section>
          )}

          {filter === 'ignored' && (
            <section className="space-y-3" data-testid="section-ignored">
              <div className="flex items-baseline justify-between gap-2">
                <h2 className="section-title text-base text-[var(--foreground)]">Ignored patterns</h2>
                <span className="text-xs text-[var(--muted)]">{visibleIgnored.length}</span>
              </div>
              {visibleIgnored.length === 0 ? (
                <p className="text-xs text-[var(--muted)]">
                  Nothing ignored. “Not a pattern” puts detections here.
                </p>
              ) : (
                <div className="space-y-3">
                  {visibleIgnored.map((pattern) => (
                    <PatternCard
                      key={pattern.id}
                      pattern={pattern}
                      onRename={renamePattern}
                      onPause={setPaused}
                      onMerge={mergePattern}
                      onDelete={deletePattern}
                      onOpen={loadDetail}
                      mergeOptions={known}
                      busy={busy}
                    />
                  ))}
                </div>
              )}
            </section>
          )}

          {showEpisodes && (
            <section className="space-y-2" data-testid="section-episodes">
              <div className="flex items-baseline justify-between gap-2">
                <h2 className="section-title text-base text-[var(--foreground)]">Recent occurrences</h2>
                <span className="text-xs text-[var(--muted)]">
                  {loadedAt ? `updated ${new Date(loadedAt).toLocaleTimeString()}` : ''}
                </span>
              </div>
              {visibleEpisodes.length === 0 ? (
                <p className="text-xs text-[var(--muted)]">
                  No recent occurrences. Potaeto records them as the sensors see them.
                </p>
              ) : (
                <div className="card px-4" data-testid="episode-list">
                  {visibleEpisodes.map((episode) => (
                    <EpisodeRow
                      key={episode.id}
                      episode={episode}
                      patternName={episode.patternId ? patternNames.get(episode.patternId) : null}
                      patternIsCandidate={
                        episode.patternId ? candidateIds.has(episode.patternId) : false
                      }
                      onFeedback={feedback}
                      onName={nameEpisode}
                      busy={busy}
                    />
                  ))}
                </div>
              )}
            </section>
          )}
        </div>
      )}

      {detailOpenId && (
        <>
          {detailLoading && (
            <div className="fixed inset-0 z-50 flex justify-end bg-black/40 backdrop-blur-sm">
              <div
                role="status"
                aria-label="Loading pattern"
                className="h-full w-full max-w-md bg-[var(--card)] border-l border-[var(--card-border)] p-6 text-sm text-[var(--muted)]"
              >
                Loading pattern…
              </div>
            </div>
          )}

          {!detailLoading && detailError && (
            <div className="fixed inset-0 z-50 flex justify-end bg-black/40 backdrop-blur-sm">
              <div
                role="dialog"
                aria-modal="true"
                aria-label="Pattern details"
                className="h-full w-full max-w-md bg-[var(--card)] border-l border-[var(--card-border)] p-6 space-y-3"
              >
                <p className="text-sm font-semibold text-[var(--foreground)]">
                  Couldn&apos;t load this pattern.
                </p>
                <p className="text-xs text-[var(--muted)]">{detailError}</p>
                <div className="flex gap-2">
                  <button
                    type="button"
                    className="btn-primary text-xs px-4 py-2"
                    onClick={() => void loadDetail(detailOpenId)}
                  >
                    Retry
                  </button>
                  <button type="button" className="btn-secondary text-xs px-4 py-2" onClick={closeDetail}>
                    Close
                  </button>
                </div>
              </div>
            </div>
          )}

          {!detailLoading && !detailError && detail && (
            <PatternDetail
              detail={detail}
              now={loadedAt ?? 0}
              onClose={closeDetail}
              onRename={renamePattern}
              onPause={setPaused}
              onDelete={deletePattern}
              onFeedback={feedback}
              onName={nameEpisode}
              busy={busy}
            />
          )}
        </>
      )}

      <footer className="mt-12 text-center py-4 text-xs text-[var(--muted)] border-t border-[var(--card-border)]">
        Patterns are observations, not rules — Potaeto never acts on them without asking.
      </footer>
        </>
      )}
    </main>
  );
}

export default function PatternsPage() {
  return (
    <CoreProvider>
      <PatternsPageContent />
    </CoreProvider>
  );
}
