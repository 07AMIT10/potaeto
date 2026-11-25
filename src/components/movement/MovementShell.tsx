'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import Link from 'next/link';
import { useCore } from '@/components/providers/CoreProvider';
import { MovementApi } from '@/lib/movement/api';
import { distance, localDate } from '@/lib/movement/format';
import type {
  ListSessionsParams,
  MovementPlace,
  MovementSession,
  MovementSummary,
  MovementTrend,
} from '@/lib/movement/types';
import { SessionCard, dayLabel } from './SessionCard';
import { CaptureSetup } from './CaptureSetup';
import { UnsureInbox } from './UnsureInbox';
import { WeekStrip } from './WeekStrip';

type Filter = 'all' | 'walks' | 'runs' | 'unsure' | 'dismissed';

const FILTERS: Array<{ id: Filter; label: string }> = [
  { id: 'all', label: 'All' },
  { id: 'walks', label: 'Walks' },
  { id: 'runs', label: 'Runs' },
  { id: 'unsure', label: 'Unsure' },
  { id: 'dismissed', label: 'Dismissed' },
];

/**
 * One page of the archive list. The core caps `limit` at 100 and supports
 * `offset`, so older walks stay reachable by appending pages.
 */
const PAGE_SIZE = 100;

const FILTER_PARAMS: Record<Filter, ListSessionsParams> = {
  all: { status: 'recorded' },
  walks: { status: 'recorded', kind: 'walk' },
  runs: { status: 'recorded', kind: 'run' },
  unsure: { status: 'candidate' },
  dismissed: { status: 'dismissed' },
};

function statusFor(filter: Filter): MovementSession['status'] {
  if (filter === 'unsure') return 'candidate';
  if (filter === 'dismissed') return 'dismissed';
  return 'recorded';
}

function kindFor(filter: Filter): MovementSession['kind'] | null {
  if (filter === 'walks') return 'walk';
  if (filter === 'runs') return 'run';
  return null;
}

function SummarySkeleton() {
  return (
    <section className="card p-4" aria-busy="true">
      <div className="h-4 w-24 animate-pulse rounded bg-[var(--card-border)]" />
      <div className="mt-3 grid grid-cols-3 gap-2">
        {Array.from({ length: 3 }, (_, index) => (
          <div key={index} className="h-10 animate-pulse rounded-lg bg-[var(--card-border)]" />
        ))}
      </div>
      <span className="sr-only">Loading this week&apos;s movement…</span>
    </section>
  );
}

function ListSkeleton() {
  return (
    <div className="flex flex-col gap-3" aria-busy="true">
      {Array.from({ length: 2 }, (_, index) => (
        <div key={index} className="card h-28 animate-pulse" />
      ))}
      <span className="sr-only">Loading your movement…</span>
    </div>
  );
}

interface SummaryCardProps {
  summary: MovementSummary;
}

function SummaryCard({ summary }: SummaryCardProps) {
  const minutes = Math.round(summary.movingS / 60);
  return (
    <section className="card min-w-0 p-4" aria-label="This week summary">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h2 className="text-sm font-semibold text-[var(--foreground)]">This week</h2>
        <p className="text-[11px] text-[var(--muted)]">
          {dayLabel(summary.fromDate)} – {dayLabel(summary.toDate)}
        </p>
      </div>
      <dl className="mt-3 grid grid-cols-3 gap-2">
        <div className="min-w-0">
          <dt className="text-[10px] uppercase tracking-wide text-[var(--muted)]">Moving</dt>
          <dd className="mt-0.5 text-lg font-bold text-[var(--foreground)]">{minutes} min</dd>
        </div>
        <div className="min-w-0">
          <dt className="text-[10px] uppercase tracking-wide text-[var(--muted)]">Distance</dt>
          <dd className="mt-0.5 text-lg font-bold text-[var(--foreground)]">
            {distance(summary.distanceM)}
          </dd>
        </div>
        <div className="min-w-0">
          <dt className="text-[10px] uppercase tracking-wide text-[var(--muted)]">Active days</dt>
          <dd className="mt-0.5 text-lg font-bold text-[var(--foreground)]">
            {summary.activeDays} {summary.activeDays === 1 ? 'day' : 'days'}
          </dd>
        </div>
      </dl>
      {summary.candidateCount > 0 && (
        <p className="mt-3 text-[11px] text-[var(--muted)]">
          {summary.candidateCount} unsure{' '}
          {summary.candidateCount === 1 ? 'walk is' : 'walks are'} waiting in Unsure and not
          counted here.
        </p>
      )}
    </section>
  );
}

/**
 * The Movement archive: a truthful weekly summary, a consistency strip, filter
 * chips, a day-grouped list, and separate Unsure / Dismissed views.
 */
export function MovementShell() {
  const { client } = useCore();
  const api = useMemo(() => new MovementApi(client), [client]);

  const [filter, setFilter] = useState<Filter>('all');
  const [searchInput, setSearchInput] = useState('');
  // What the search box commits to after a short pause. Keeps typing from
  // firing a core request on every keystroke.
  const [search, setSearch] = useState('');
  const [sessions, setSessions] = useState<MovementSession[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  // Filters are switched faster than a slow core answers. Only the newest
  // request may write state; an older reply arriving last is discarded.
  const listRequestRef = useRef(0);
  // Server rows fetched for the current view (before the defensive client
  // filter), i.e. the offset the next "Load more" page starts at.
  const loadedRef = useRef(0);
  // True while the last page returned a full `PAGE_SIZE`, so another page may
  // exist. The core reports only the page length, not a real total.
  const [hasMore, setHasMore] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  // A failed "Load more" page keeps the loaded list and offers a retry; it
  // must not blank the archive like a failed first page does.
  const [moreError, setMoreError] = useState<string | null>(null);

  // Commit the search box 300 ms after the last keystroke. Clearing the field
  // commits immediately through the clear button's handler.
  useEffect(() => {
    const timer = setTimeout(() => {
      const next = searchInput.trim();
      setSearch((current) => (current === next ? current : next));
    }, 300);
    return () => clearTimeout(timer);
  }, [searchInput]);

  const [summary, setSummary] = useState<MovementSummary | null>(null);
  const [trend, setTrend] = useState<MovementTrend | null>(null);
  const [places, setPlaces] = useState<MovementPlace[]>([]);
  const [overviewLoading, setOverviewLoading] = useState(true);
  const [overviewError, setOverviewError] = useState<string | null>(null);

  const loadSessions = useCallback(
    async (mode: 'replace' | 'append' = 'replace') => {
      const requestId = listRequestRef.current + 1;
      listRequestRef.current = requestId;
      if (mode === 'append') {
        setLoadingMore(true);
        setMoreError(null);
      } else {
        setLoading(true);
        setError(null);
        setActionError(null);
        setMoreError(null);
        setSessions([]);
      }
      try {
        const offset = mode === 'append' ? loadedRef.current : 0;
        const rows = await api.listSessions({
          ...FILTER_PARAMS[filter],
          ...(search ? { q: search } : {}),
          limit: PAGE_SIZE,
          ...(offset > 0 ? { offset } : {}),
        });
        if (requestId !== listRequestRef.current) return;
        const status = statusFor(filter);
        const kind = kindFor(filter);
        // The core already filters; drop anything that belongs to another view
        // so candidate and dismissed rows can never leak into the totals.
        const view = rows.filter(
          (row) => row.status === status && (kind === null || row.kind === kind),
        );
        loadedRef.current = offset + rows.length;
        // A short page means the core returned everything that matches; the
        // list response carries no total, so this is the honest end signal.
        setHasMore(rows.length >= PAGE_SIZE);
        if (mode === 'append') {
          setSessions((previous) => {
            const known = new Set(previous.map((row) => row.id));
            return [...previous, ...view.filter((row) => !known.has(row.id))];
          });
        } else {
          setSessions(view);
        }
      } catch (err) {
        if (requestId !== listRequestRef.current) return;
        if (mode === 'append') {
          setMoreError(
            err instanceof Error ? err.message : 'Could not load older walks.',
          );
        } else {
          setError(err instanceof Error ? err.message : 'Could not load your walks.');
        }
      } finally {
        if (requestId === listRequestRef.current) {
          if (mode === 'append') setLoadingMore(false);
          else setLoading(false);
        }
      }
    },
    [api, filter, search],
  );

  const loadOverview = useCallback(async () => {
    setOverviewLoading(true);
    setOverviewError(null);
    const [summaryResult, trendResult, placesResult] = await Promise.allSettled([
      api.summary({ period: 'week' }),
      api.trend({ weeks: 12 }),
      api.places(),
    ]);

    const failures: string[] = [];
    if (summaryResult.status === 'fulfilled') setSummary(summaryResult.value);
    else {
      failures.push(
        summaryResult.reason instanceof Error
          ? summaryResult.reason.message
          : 'Could not load this week’s totals.',
      );
    }

    if (trendResult.status === 'fulfilled') setTrend(trendResult.value);
    else {
      failures.push(
        trendResult.reason instanceof Error
          ? trendResult.reason.message
          : 'Could not load the weekly trend.',
      );
    }

    // Places only label cards; a failure must not blank a good summary.
    if (placesResult.status === 'fulfilled') setPlaces(placesResult.value);
    else {
      failures.push(
        placesResult.reason instanceof Error
          ? placesResult.reason.message
          : 'Could not load your places.',
      );
    }

    setOverviewError(failures.length > 0 ? failures.join(' ') : null);
    setOverviewLoading(false);
  }, [api]);

  useEffect(() => {
    void loadSessions();
    // A filter change or unmount invalidates any request still in flight.
    return () => {
      listRequestRef.current += 1;
    };
  }, [loadSessions]);

  useEffect(() => {
    void loadOverview();
  }, [loadOverview]);

  const placeNames = useMemo(() => {
    const names: Record<string, string> = {};
    for (const entry of places) names[entry.id] = entry.name;
    return names;
  }, [places]);

  const groups = useMemo(() => {
    const map = new Map<string, MovementSession[]>();
    for (const session of sessions) {
      const key = localDate(session.startedAt, session.tzOffsetMin) || 'Unknown date';
      const bucket = map.get(key);
      if (bucket) bucket.push(session);
      else map.set(key, [session]);
    }
    return Array.from(map.entries());
  }, [sessions]);

  const updateStatus = useCallback(
    async (sessionId: string, status: 'recorded' | 'dismissed') => {
      setBusyId(sessionId);
      setActionError(null);
      try {
        await api.updateSession(sessionId, { status });
        await Promise.all([loadSessions(), loadOverview()]);
      } catch (err) {
        setActionError(
          err instanceof Error ? err.message : 'Could not update this walk.',
        );
      } finally {
        setBusyId(null);
      }
    },
    [api, loadSessions, loadOverview],
  );

  const archiveEmpty =
    !loading &&
    !error &&
    filter === 'all' &&
    sessions.length === 0 &&
    summary !== null &&
    summary.sessions === 0;

  return (
    <section className="flex min-w-0 flex-col gap-5" aria-label="Movement archive">
      <div>
        <h1 className="text-2xl font-bold tracking-tight text-[var(--foreground)]">Movement</h1>
        <p className="mt-1 text-sm text-[var(--muted)]">
          Your private walks and runs. Nothing here counts until it is recorded.
        </p>
      </div>

      <CaptureSetup />

      {overviewError && (
        <div className="card p-4 text-center" role="alert">
          <p className="text-sm font-semibold text-[var(--foreground)]">
            Some movement data could not load
          </p>
          <p className="mt-1 break-words text-xs text-[var(--muted)]">{overviewError}</p>
          <button
            type="button"
            className="btn-secondary mt-3 px-4 py-2 text-xs"
            onClick={() => void loadOverview()}
          >
            Try again
          </button>
        </div>
      )}

      {overviewLoading && !summary && <SummarySkeleton />}

      {summary && summary.sessions > 0 && <SummaryCard summary={summary} />}

      <WeekStrip weeks={trend?.weeks ?? []} loading={overviewLoading && trend === null} />

      <form
        className="flex w-full gap-2"
        role="search"
        aria-label="Search your walks"
        onSubmit={(event) => event.preventDefault()}
      >
        <label htmlFor="movement-search" className="sr-only">
          Search sessions
        </label>
        <input
          id="movement-search"
          type="search"
          value={searchInput}
          onChange={(event) => setSearchInput(event.target.value)}
          placeholder="Search note, route, or place"
          className="input-field min-w-0 flex-1"
          autoComplete="off"
        />
        {searchInput && (
          <button
            type="button"
            className="btn-secondary min-h-11 px-3 py-2 text-xs"
            aria-label="Clear search"
            onClick={() => {
              setSearchInput('');
              setSearch('');
            }}
          >
            ✕
          </button>
        )}
      </form>

      <div
        className="flex flex-wrap gap-2"
        role="group"
        aria-label="Filter movement sessions"
      >
        {FILTERS.map((entry) => {
          const active = filter === entry.id;
          return (
            <button
              key={entry.id}
              type="button"
              aria-pressed={active}
              className={`min-h-11 rounded-xl border px-3 py-2 text-xs font-semibold transition-all ${
                active
                  ? 'border-potato-500 bg-potato-500 text-white shadow-sm'
                  : 'border-[var(--card-border)] bg-[var(--card)] text-[var(--muted)] hover:text-[var(--foreground)]'
              }`}
              onClick={() => setFilter(entry.id)}
            >
              {entry.label}
            </button>
          );
        })}
      </div>

      {error && (
        <div className="card p-4 text-center" role="alert">
          <p className="text-sm font-semibold text-[var(--foreground)]">
            Could not load your walks
          </p>
          <p className="mt-1 break-words text-xs text-[var(--muted)]">{error}</p>
          <button
            type="button"
            className="btn-secondary mt-3 px-4 py-2 text-xs"
            onClick={() => void loadSessions()}
          >
            Try again
          </button>
        </div>
      )}

      {actionError && (
        <div className="card p-3 text-center" role="alert">
          <p className="text-sm font-semibold text-[var(--foreground)]">
            Could not update this walk
          </p>
          <p className="mt-1 break-words text-xs text-[var(--muted)]">{actionError}</p>
        </div>
      )}

      {!error && filter === 'unsure' && !loading && sessions.length > 0 && (
        <UnsureInbox
          sessions={sessions}
          placeNames={placeNames}
          busyId={busyId}
          onKeep={(sessionId) => updateStatus(sessionId, 'recorded')}
          onDismiss={(sessionId) => updateStatus(sessionId, 'dismissed')}
        />
      )}

      {!error && filter === 'dismissed' && !loading && sessions.length > 0 && (
        <ul className="flex flex-col gap-3" aria-label="Dismissed movement sessions">
          {sessions.map((session) => (
            <li key={session.id}>
              <SessionCard
                session={session}
                placeName={session.placeId ? placeNames[session.placeId] : null}
                actions={
                  <button
                    type="button"
                    className="btn-secondary min-h-11 px-4 py-2 text-xs"
                    aria-label={`Restore session ${session.id}`}
                    disabled={busyId === session.id}
                    onClick={() => void updateStatus(session.id, 'recorded')}
                  >
                    Restore
                  </button>
                }
              />
            </li>
          ))}
        </ul>
      )}

      {!error &&
        filter !== 'unsure' &&
        filter !== 'dismissed' &&
        !loading &&
        sessions.length > 0 && (
          <div className="flex flex-col gap-5">
            {groups.map(([day, rows]) => (
              <section key={day} aria-label={`Sessions on ${dayLabel(day)}`}>
                <h2 className="mb-2 text-xs font-semibold uppercase tracking-wide text-[var(--muted)]">
                  {dayLabel(day)}
                </h2>
                <ul className="flex flex-col gap-3">
                  {rows.map((session) => (
                    <li key={session.id}>
                      <SessionCard
                        session={session}
                        placeName={session.placeId ? placeNames[session.placeId] : null}
                      />
                    </li>
                  ))}
                </ul>
              </section>
            ))}
          </div>
        )}

      {!error && loading && <ListSkeleton />}

      {!loading && !error && moreError && (
        <div className="card p-3 text-center" role="alert">
          <p className="text-sm font-semibold text-[var(--foreground)]">
            Could not load older walks
          </p>
          <p className="mt-1 break-words text-xs text-[var(--muted)]">{moreError}</p>
        </div>
      )}

      {!error && !loading && hasMore && (
        <div className="flex flex-col items-center gap-2">
          <button
            type="button"
            className="btn-secondary min-h-11 px-4 py-2 text-xs"
            disabled={loadingMore}
            onClick={() => void loadSessions('append')}
          >
            {loadingMore ? 'Loading…' : 'Load more'}
          </button>
        </div>
      )}

      {archiveEmpty && (
        <div className="card p-8 text-center">
          <p className="text-3xl" aria-hidden>
            🚶
          </p>
          <h2 className="mt-2 text-sm font-semibold text-[var(--foreground)]">No walks yet</h2>
          <p className="mx-auto mt-1 max-w-sm text-xs text-[var(--muted)]">
            Walk with the phone in your pocket and Po will record it, or ask in chat to
            import a GPX file. Nothing is estimated.
          </p>
          <Link href="/chat" className="btn-primary mt-4 inline-flex min-h-11 px-5 py-2.5 text-sm">
            Talk to Po in chat
          </Link>
        </div>
      )}

      {!error && !loading && sessions.length === 0 && !archiveEmpty && (
        <div className="card p-6 text-center">
          <h2 className="text-sm font-semibold text-[var(--foreground)]">
            {search
              ? 'Nothing matches your search.'
              : filter === 'runs'
                ? 'No runs yet.'
                : filter === 'unsure'
                  ? 'Nothing is unsure.'
                  : filter === 'dismissed'
                    ? 'Nothing dismissed.'
                    : 'No walks in this view.'}
          </h2>
          <p className="mx-auto mt-1 max-w-sm text-xs text-[var(--muted)]">
            {search
              ? 'Try different words, or clear the search.'
              : filter === 'runs'
                ? 'Po files a run here when the cadence and speed say you were running.'
                : filter === 'unsure'
                  ? 'Every automatic detection passed the confidence check, so there is nothing to review.'
                  : filter === 'dismissed'
                    ? 'Dismissed sessions stay out of totals; restore one to count it again.'
                    : 'Try another filter, or record a walk with tap-to-start.'}
          </p>
        </div>
      )}

      {!loading && !error && sessions.length > 0 && (
        <p className="text-center text-[11px] text-[var(--muted)]">
          {hasMore
            ? `Newest ${sessions.length} shown — older walks available below`
            : `${sessions.length} ${sessions.length === 1 ? 'session' : 'sessions'} in this view`}
        </p>
      )}
    </section>
  );
}
