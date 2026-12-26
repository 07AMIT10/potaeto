'use client';

import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent,
} from 'react';
import Link from 'next/link';
import { useCore } from '@/components/providers/CoreProvider';
import { MovementApi } from '@/modules/movement/lib/api';
import { distance, localDate } from '@/modules/movement/lib/format';
import type {
  MovementPlace,
  MovementSession,
  MovementSummary,
  MovementTrend,
} from '@/modules/movement/lib/types';
import { SessionCard, dayLabel } from './SessionCard';
import { MovementOverview } from './MovementOverview';
import { UnsureInbox } from './UnsureInbox';
import { WeekStrip } from './WeekStrip';

type Filter = 'all' | 'walks' | 'runs' | 'unsure' | 'dismissed';
type ListStatus = 'recorded' | 'candidate' | 'dismissed';
type ListCache = Record<ListStatus, MovementSession[] | null>;

/** The core caps one page at 100; older walks are appended by offset. */
const PAGE_SIZE = 100;

const FILTERS: Array<{ id: Filter; label: string }> = [
  { id: 'all', label: 'All' },
  { id: 'walks', label: 'Walks' },
  { id: 'runs', label: 'Runs' },
  { id: 'unsure', label: 'Unsure' },
  { id: 'dismissed', label: 'Dismissed' },
];

function statusFor(filter: Filter): ListStatus {
  if (filter === 'unsure') return 'candidate';
  if (filter === 'dismissed') return 'dismissed';
  return 'recorded';
}

function kindFor(filter: Filter): MovementSession['kind'] | null {
  if (filter === 'walks') return 'walk';
  if (filter === 'runs') return 'run';
  return null;
}

function addDays(date: string, days: number): string | null {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) return null;
  const parsed = new Date(`${date}T00:00:00Z`);
  if (!Number.isFinite(parsed.getTime())) return null;
  parsed.setUTCDate(parsed.getUTCDate() + days);
  return parsed.toISOString().slice(0, 10);
}

function mondayStart(date: string): string | null {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) return null;
  const parsed = new Date(`${date}T00:00:00Z`);
  if (!Number.isFinite(parsed.getTime())) return null;
  const daysSinceMonday = (parsed.getUTCDay() + 6) % 7;
  parsed.setUTCDate(parsed.getUTCDate() - daysSinceMonday);
  return parsed.toISOString().slice(0, 10);
}

function focusAndScroll(target: HTMLElement | null): void {
  if (!target) return;
  const reducedMotion =
    typeof window.matchMedia === 'function' &&
    window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  target.scrollIntoView?.({ behavior: reducedMotion ? 'auto' : 'smooth', block: 'center' });
  target.focus({ preventScroll: true });
}

function SummarySkeleton() {
  return (
    <section className="card p-4" aria-busy="true" aria-label="Loading weekly summary">
      <div className="h-4 w-24 animate-pulse rounded bg-[var(--card-border)] motion-reduce:animate-none" />
      <div className="mt-3 grid grid-cols-3 gap-2">
        {Array.from({ length: 3 }, (_, index) => (
          <div
            key={index}
            className="h-16 animate-pulse rounded-xl bg-[var(--card-border)] motion-reduce:animate-none"
          />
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
        <div key={index} className="card h-36 animate-pulse motion-reduce:animate-none" />
      ))}
      <span className="sr-only">Loading your movement…</span>
    </div>
  );
}

interface SummaryHeroProps {
  summary: MovementSummary;
  onFocus: (target: 'time' | 'distance' | 'days') => void;
}

function SummaryHero({ summary, onFocus }: SummaryHeroProps) {
  const tiles = [
    { label: 'Moving time', value: `${Math.round(summary.movingS / 60)} min`, target: 'time' },
    { label: 'Distance', value: distance(summary.distanceM), target: 'distance' },
    {
      label: 'Active days',
      value: `${summary.activeDays} ${summary.activeDays === 1 ? 'day' : 'days'}`,
      target: 'days',
    },
  ] as const;

  return (
    <section className="card min-w-0 p-4" aria-label="Weekly movement summary">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h2 className="text-sm font-semibold text-[var(--foreground)]">This week</h2>
        <p className="text-[11px] text-[var(--muted)]">
          {dayLabel(summary.fromDate)} – {dayLabel(summary.toDate)}
        </p>
      </div>
      <dl className="mt-3 grid grid-cols-3 gap-2">
        {tiles.map((tile) => (
          <div key={tile.label} className="min-w-0">
            <dt className="sr-only">{tile.label}</dt>
            <dd>
              <button
                type="button"
                className="flex min-h-16 w-full min-w-0 flex-col justify-center rounded-xl border border-[var(--card-border)] p-2 text-left transition-[background-color,border-color,transform] duration-200 hover:border-potato-300 hover:bg-potato-500/5 active:scale-[0.98] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-potato-500 motion-reduce:transform-none motion-reduce:transition-none"
                aria-label={`${tile.label}: ${tile.value}`}
                onClick={() => onFocus(tile.target)}
              >
                <span
                  className="text-[10px] uppercase tracking-wide text-[var(--muted)]"
                  aria-hidden="true"
                >
                  {tile.label}
                </span>
                <span
                  className="mt-0.5 truncate text-lg font-bold text-[var(--foreground)]"
                  aria-hidden="true"
                >
                  {tile.value}
                </span>
              </button>
            </dd>
          </div>
        ))}
      </dl>
      {summary.candidateCount > 0 && (
        <p className="mt-3 text-[11px] text-[var(--muted)]">
          {summary.candidateCount} unsure {summary.candidateCount === 1 ? 'walk is' : 'walks are'}{' '}
          waiting for review and not counted here.
        </p>
      )}
    </section>
  );
}

interface FilterControlProps {
  value: Filter;
  counts: Record<Filter, number | null>;
  onChange: (filter: Filter) => void;
}

function FilterControl({ value, counts, onChange }: FilterControlProps) {
  const tabRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const containerRef = useRef<HTMLDivElement>(null);
  const [pill, setPill] = useState({ left: 0, width: 0, ready: false });
  const countSignature = FILTERS.map((entry) => counts[entry.id] ?? '-').join(':');

  const updatePill = useCallback(() => {
    const index = FILTERS.findIndex((entry) => entry.id === value);
    const tab = tabRefs.current[index];
    if (!tab) return;
    setPill({ left: tab.offsetLeft, width: tab.offsetWidth, ready: true });
  }, [value]);

  useEffect(() => {
    updatePill();
    const container = containerRef.current;
    if (!container) return;
    const observer =
      typeof ResizeObserver === 'function' ? new ResizeObserver(updatePill) : null;
    observer?.observe(container);
    window.addEventListener('resize', updatePill);
    return () => {
      observer?.disconnect();
      window.removeEventListener('resize', updatePill);
    };
  }, [countSignature, updatePill]);

  function moveFocus(event: KeyboardEvent<HTMLButtonElement>, index: number): void {
    let nextIndex: number;
    switch (event.key) {
      case 'ArrowRight':
      case 'ArrowDown':
        nextIndex = (index + 1) % FILTERS.length;
        break;
      case 'ArrowLeft':
      case 'ArrowUp':
        nextIndex = (index - 1 + FILTERS.length) % FILTERS.length;
        break;
      case 'Home':
        nextIndex = 0;
        break;
      case 'End':
        nextIndex = FILTERS.length - 1;
        break;
      default:
        return;
    }
    event.preventDefault();
    const next = FILTERS[nextIndex].id;
    onChange(next);
    tabRefs.current[nextIndex]?.focus();
  }

  return (
    <div
      ref={containerRef}
      className="relative flex min-w-0 gap-1 overflow-x-auto rounded-2xl border border-[var(--card-border)] bg-[var(--card)] p-1"
      role="tablist"
      aria-label="Filter movement sessions"
    >
      <span
        className={`pointer-events-none absolute bottom-1 top-1 left-0 rounded-xl bg-potato-500 shadow-sm transition-transform duration-200 ease-out motion-reduce:transition-none ${
          pill.ready ? '' : 'invisible'
        }`}
        style={{ width: pill.width, transform: `translate3d(${pill.left}px, 0, 0)` }}
        aria-hidden="true"
      />
      {FILTERS.map((entry, index) => {
        const active = value === entry.id;
        const count = counts[entry.id];
        return (
          <button
            key={entry.id}
            ref={(tab) => {
              tabRefs.current[index] = tab;
            }}
            type="button"
            id={`movement-filter-${entry.id}`}
            role="tab"
            aria-selected={active}
            aria-controls="movement-history-results"
            tabIndex={active ? 0 : -1}
            className={`relative z-10 min-h-11 min-w-[4.5rem] flex-1 whitespace-nowrap rounded-xl px-2 py-2 text-xs font-semibold transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-potato-500 ${
              active ? 'text-white' : 'text-[var(--muted)] hover:text-[var(--foreground)]'
            }`}
            onClick={() => onChange(entry.id)}
            onKeyDown={(event) => moveFocus(event, index)}
          >
            {entry.label}
            {count !== null && (
              <>
                {' '}
                <span className={active ? 'text-white/85' : 'text-[var(--muted)]'}>
                  {count}
                </span>
              </>
            )}
          </button>
        );
      })}
    </div>
  );
}

/** The private movement archive, extracted so the shell can host it as a tab. */
export function HistoryView() {
  const { client } = useCore();
  const api = useMemo(() => new MovementApi(client), [client]);

  const [filter, setFilter] = useState<Filter>('all');
  // The archive has two presentations: the session list (default) and the
  // all-routes overview map ported from the movement pack.
  const [viewMode, setViewMode] = useState<'list' | 'overview'>('list');
  const [lists, setLists] = useState<ListCache>({
    recorded: null,
    candidate: null,
    dismissed: null,
  });
  const listsRef = useRef(lists);
  const activeFilterRef = useRef<Filter>('all');
  // Only the newest list request may write the cache, loading state, or error.
  const listRequestRef = useRef(0);
  const [listLoading, setListLoading] = useState(true);
  const [listError, setListError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [selectedWeek, setSelectedWeek] = useState<string | null>(null);
  const [searchInput, setSearchInput] = useState('');
  // Committed search after a short pause, so typing does not hit the core on
  // every keystroke; clearing the box commits immediately.
  const [search, setSearch] = useState('');
  const searchRef = useRef('');
  const loadedRef = useRef<Record<ListStatus, number>>({
    recorded: 0,
    candidate: 0,
    dismissed: 0,
  });
  const [hasMore, setHasMore] = useState<Record<ListStatus, boolean>>({
    recorded: false,
    candidate: false,
    dismissed: false,
  });
  const [loadingMore, setLoadingMore] = useState(false);
  const [moreError, setMoreError] = useState<string | null>(null);

  const [summary, setSummary] = useState<MovementSummary | null>(null);
  const [trend, setTrend] = useState<MovementTrend | null>(null);
  const [places, setPlaces] = useState<MovementPlace[]>([]);
  const [overviewLoading, setOverviewLoading] = useState(true);
  const [overviewError, setOverviewError] = useState<string | null>(null);

  const weekSectionRef = useRef<HTMLElement>(null);
  const weekBarsRef = useRef<HTMLUListElement>(null);
  const sessionListRef = useRef<HTMLElement>(null);

  const storeLists = useCallback((next: ListCache) => {
    listsRef.current = next;
    setLists(next);
  }, []);

  const fetchLists = useCallback(
    async (
      statuses: ListStatus[],
      force = false,
      mode: 'replace' | 'append' = 'replace',
    ) => {
      const pending =
        mode === 'append'
          ? statuses
          : statuses.filter((status) => force || listsRef.current[status] === null);
      if (pending.length === 0) return;

      const requestId = listRequestRef.current + 1;
      listRequestRef.current = requestId;
      const activeStatus = statusFor(activeFilterRef.current);
      const updatesActiveList = pending.includes(activeStatus);
      if (updatesActiveList) {
        setListError(null);
        if (mode === 'append') {
          setLoadingMore(true);
          setMoreError(null);
        } else {
          setListLoading(true);
        }
      }

      try {
        const results = await Promise.all(
          pending.map(async (status) => {
            const offset = mode === 'append' ? loadedRef.current[status] : 0;
            const rows = await api.listSessions({
              status,
              q: search || undefined,
              limit: PAGE_SIZE,
              ...(offset > 0 ? { offset } : {}),
            });
            return [
              status,
              rows.filter((row) => row.status === status),
              rows.length,
              offset,
            ] as const;
          }),
        );
        if (requestId !== listRequestRef.current) return;
        const next = { ...listsRef.current };
        const moreUpdates: Partial<Record<ListStatus, boolean>> = {};
        for (const [status, rows, returned, offset] of results) {
          if (mode === 'append') {
            const previous = next[status] ?? [];
            const known = new Set(previous.map((row) => row.id));
            next[status] = [
              ...previous,
              ...rows.filter((row) => !known.has(row.id)),
            ];
          } else {
            next[status] = rows;
          }
          loadedRef.current[status] = offset + returned;
          moreUpdates[status] = returned >= PAGE_SIZE;
        }
        storeLists(next);
        setHasMore((previous) => ({ ...previous, ...moreUpdates }));
      } catch (err) {
        if (requestId !== listRequestRef.current) return;
        if (updatesActiveList) {
          if (mode === 'append') {
            setMoreError(
              err instanceof Error ? err.message : 'Could not load older walks.',
            );
          } else {
            setListError(
              err instanceof Error ? err.message : 'Could not load your movement.',
            );
          }
        }
      } finally {
        if (requestId === listRequestRef.current && updatesActiveList) {
          setListLoading(false);
          setLoadingMore(false);
        }
      }
    },
    [api, search, storeLists],
  );

  const loadOverview = useCallback(async () => {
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

  const reloadOverview = useCallback(async () => {
    setOverviewLoading(true);
    setOverviewError(null);
    await loadOverview();
  }, [loadOverview]);

  // Commit the search box 300 ms after the last keystroke. Clearing the field
  // commits immediately through the clear button's handler.
  useEffect(() => {
    const timer = setTimeout(() => {
      const next = searchInput.trim();
      setSearch((current) => (current === next ? current : next));
    }, 300);
    return () => clearTimeout(timer);
  }, [searchInput]);

  useEffect(() => {
    activeFilterRef.current = filter;
    const status = statusFor(filter);
    const searchChanged = searchRef.current !== search;
    if (searchChanged) {
      searchRef.current = search;
      loadedRef.current = { recorded: 0, candidate: 0, dismissed: 0 };
      setHasMore({ recorded: false, candidate: false, dismissed: false });
      setLoadingMore(false);
      setMoreError(null);
      storeLists({ recorded: null, candidate: null, dismissed: null });
    }
    if (listsRef.current[status] === null) {
      void fetchLists([status], searchChanged);
    } else {
      setListLoading(false);
      setListError(null);
    }
    // A filter/search change or unmount invalidates any request in flight.
    return () => {
      listRequestRef.current += 1;
    };
  }, [fetchLists, filter, search, storeLists]);

  useEffect(() => {
    void loadOverview();
  }, [loadOverview]);

  const selectFilter = useCallback((next: Filter) => {
    activeFilterRef.current = next;
    setFilter(next);
    setActionError(null);
    setMoreError(null);
    const status = statusFor(next);
    setListLoading(listsRef.current[status] === null);
    setListError(null);
  }, []);

  const loadMore = useCallback(async () => {
    const status = statusFor(activeFilterRef.current);
    if (!hasMore[status] || loadingMore) return;
    await fetchLists([status], false, 'append');
  }, [fetchLists, hasMore, loadingMore]);

  const invalidateList = useCallback(
    (status: ListStatus) => {
      storeLists({ ...listsRef.current, [status]: null });
    },
    [storeLists],
  );

  const updateStatus = useCallback(
    async (sessionId: string, status: 'recorded' | 'dismissed') => {
      const sourceStatus = statusFor(activeFilterRef.current);
      setBusyId(sessionId);
      setActionError(null);
      try {
        await api.updateSession(sessionId, { status });
        const refresh: ListStatus[] = status === 'recorded' ? ['recorded'] : [];
        if (!refresh.includes(sourceStatus)) refresh.push(sourceStatus);
        if (status === 'dismissed' && sourceStatus !== 'dismissed') invalidateList('dismissed');
        await fetchLists(refresh, true);
        await reloadOverview();
      } catch (err) {
        setActionError(err instanceof Error ? err.message : 'Could not update this session.');
      } finally {
        setBusyId(null);
      }
    },
    [api, fetchLists, invalidateList, reloadOverview],
  );

  const placeNames = useMemo(() => {
    const names: Record<string, string> = {};
    for (const entry of places) names[entry.id] = entry.name;
    return names;
  }, [places]);

  const counts = useMemo<Record<Filter, number | null>>(() => {
    const recordedRows = lists.recorded;
    return {
      all: recordedRows?.length ?? null,
      walks: recordedRows?.filter((row) => row.kind === 'walk').length ?? null,
      runs: recordedRows?.filter((row) => row.kind === 'run').length ?? null,
      unsure: lists.candidate?.length ?? null,
      dismissed: lists.dismissed?.length ?? null,
    };
  }, [lists]);

  const activeStatus = statusFor(filter);
  const activeRows = useMemo(() => lists[activeStatus] ?? [], [activeStatus, lists]);
  const kind = kindFor(filter);
  const weekEnd = selectedWeek ? addDays(selectedWeek, 6) : null;
  const visibleSessions = useMemo(() => {
    return activeRows.filter((session) => {
      if (kind !== null && session.kind !== kind) return false;
      if (!selectedWeek || !weekEnd) return true;
      const date = localDate(session.startedAt, session.tzOffsetMin);
      return date >= selectedWeek && date <= weekEnd;
    });
  }, [activeRows, kind, selectedWeek, weekEnd]);

  const groups = useMemo(() => {
    const map = new Map<string, MovementSession[]>();
    for (const session of visibleSessions) {
      const key = localDate(session.startedAt, session.tzOffsetMin) || 'Unknown date';
      const bucket = map.get(key);
      if (bucket) bucket.push(session);
      else map.set(key, [session]);
    }
    return Array.from(map.entries());
  }, [visibleSessions]);

  const archiveEmpty =
    !listLoading &&
    !listError &&
    filter === 'all' &&
    lists.recorded?.length === 0 &&
    summary !== null &&
    summary.sessions === 0;

  function focusSummaryTarget(target: 'time' | 'distance' | 'days'): void {
    if (summary) setSelectedWeek(mondayStart(summary.fromDate));
    if (target === 'time') focusAndScroll(weekSectionRef.current);
    else if (target === 'days') focusAndScroll(weekBarsRef.current ?? weekSectionRef.current);
    else focusAndScroll(sessionListRef.current);
  }

  const viewToggle = (
    <div className="flex flex-wrap gap-2" role="group" aria-label="History view">
      {(
        [
          { id: 'list', label: 'List' },
          { id: 'overview', label: 'Overview' },
        ] as Array<{ id: 'list' | 'overview'; label: string }>
      ).map((entry) => {
        const activeView = viewMode === entry.id;
        return (
          <button
            key={entry.id}
            type="button"
            aria-pressed={activeView}
            className={`min-h-11 rounded-xl border px-3 py-2 text-xs font-semibold transition-all ${
              activeView
                ? 'border-potato-500 bg-potato-500 text-white shadow-sm'
                : 'border-[var(--card-border)] bg-[var(--card)] text-[var(--muted)] hover:text-[var(--foreground)]'
            }`}
            onClick={() => setViewMode(entry.id)}
          >
            {entry.label}
          </button>
        );
      })}
    </div>
  );

  // The overview map replaces the list while keeping the same page header;
  // all hooks above still run so switching back is instant and order-safe.
  if (viewMode === 'overview') {
    return (
      <section className="flex min-w-0 flex-col gap-5" aria-label="Movement history">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-[var(--foreground)]">
            Movement
          </h1>
          <p className="mt-1 text-sm text-[var(--muted)]">
            Your private walks and runs. Nothing here counts until it is recorded.
          </p>
        </div>
        {viewToggle}
        <MovementOverview />
      </section>
    );
  }

  return (
    <section className="flex min-w-0 flex-col gap-5" aria-label="Movement history">
      <div>
        <h1 className="text-2xl font-bold tracking-tight text-[var(--foreground)]">Movement</h1>
        <p className="mt-1 text-sm text-[var(--muted)]">
          Your private walks and runs. Nothing here counts until it is recorded.
        </p>
      </div>

      {viewToggle}

      {overviewError && (
        <div className="card p-4 text-center" role="alert">
          <p className="text-sm font-semibold text-[var(--foreground)]">
            Some movement data could not load
          </p>
          <p className="mt-1 break-words text-xs text-[var(--muted)]">{overviewError}</p>
          <button
            type="button"
            className="btn-secondary mt-3 min-h-11 px-4 py-2 text-xs"
            onClick={() => void reloadOverview()}
          >
            Try again
          </button>
        </div>
      )}

      {overviewLoading && !summary && <SummarySkeleton />}
      {summary && summary.sessions > 0 && <SummaryHero summary={summary} onFocus={focusSummaryTarget} />}

      <WeekStrip
        weeks={trend?.weeks ?? []}
        loading={overviewLoading && trend === null}
        sessions={lists.recorded ?? []}
        selectedWeek={selectedWeek}
        onSelectWeek={setSelectedWeek}
        sectionRef={weekSectionRef}
        barListRef={weekBarsRef}
      />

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

      <FilterControl value={filter} counts={counts} onChange={selectFilter} />

      <section
        ref={sessionListRef}
        className="min-w-0 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-4 focus-visible:outline-potato-500"
        aria-label="Movement sessions"
        tabIndex={-1}
      >
        <div
          id="movement-history-results"
          role="tabpanel"
          aria-labelledby={`movement-filter-${filter}`}
          className="flex min-w-0 flex-col gap-4"
        >
          {listError && (
            <div className="card p-4 text-center" role="alert">
              <p className="text-sm font-semibold text-[var(--foreground)]">
                Could not load your movement
              </p>
              <p className="mt-1 break-words text-xs text-[var(--muted)]">{listError}</p>
              <button
                type="button"
                className="btn-secondary mt-3 min-h-11 px-4 py-2 text-xs"
                onClick={() => void fetchLists([activeStatus], true)}
              >
                Try again
              </button>
            </div>
          )}

          {actionError && (
            <div className="card p-3 text-center" role="alert">
              <p className="text-sm font-semibold text-[var(--foreground)]">
                Could not update this session
              </p>
              <p className="mt-1 break-words text-xs text-[var(--muted)]">{actionError}</p>
            </div>
          )}

          {!listError && filter === 'unsure' && !listLoading && visibleSessions.length > 0 && (
            <UnsureInbox
              sessions={visibleSessions}
              placeNames={placeNames}
              busyId={busyId}
              onKeep={(sessionId) => updateStatus(sessionId, 'recorded')}
              onDismiss={(sessionId) => updateStatus(sessionId, 'dismissed')}
            />
          )}

          {!listError && filter === 'dismissed' && !listLoading && visibleSessions.length > 0 && (
            <details className="card min-w-0 p-4">
              <summary className="min-h-11 cursor-pointer rounded-xl text-sm font-semibold text-[var(--foreground)] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-4 focus-visible:outline-potato-500">
                <span>Dismissed sessions</span>{' '}
                <span className="text-xs font-normal text-[var(--muted)]">
                  ({visibleSessions.length})
                </span>
              </summary>
              <ul className="mt-3 flex flex-col gap-3" aria-label="Dismissed movement sessions">
                {visibleSessions.map((session) => (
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
            </details>
          )}

          {!listError &&
            filter !== 'unsure' &&
            filter !== 'dismissed' &&
            !listLoading &&
            visibleSessions.length > 0 && (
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

          {!listError && listLoading && <ListSkeleton />}

          {archiveEmpty && (
            <div className="card p-8 text-center">
              <p className="text-3xl" aria-hidden>
                🚶
              </p>
              <h2 className="mt-2 text-sm font-semibold text-[var(--foreground)]">
                Your archive is ready for its first session
              </h2>
              <p className="mx-auto mt-1 max-w-sm text-xs text-[var(--muted)]">
                Record a walk with tap-to-start, or ask Po in chat to import a GPX file.
                Nothing is estimated.
              </p>
              <Link href="/chat" className="btn-primary mt-4 min-h-11 px-5 py-2.5 text-sm">
                Talk to Po in chat
              </Link>
            </div>
          )}

          {!listError &&
            !listLoading &&
            lists[activeStatus] !== null &&
            visibleSessions.length === 0 &&
            !archiveEmpty && (
              <div className="card p-6 text-center">
                <h2 className="text-sm font-semibold text-[var(--foreground)]">
                  {selectedWeek
                    ? 'No sessions in this week'
                    : filter === 'runs'
                      ? 'No runs yet'
                      : filter === 'walks'
                        ? 'No walks yet'
                        : filter === 'unsure'
                          ? 'Nothing needs review'
                          : filter === 'dismissed'
                            ? 'Nothing dismissed'
                            : 'No sessions in this view'}
                </h2>
                <p className="mx-auto mt-1 max-w-sm text-xs text-[var(--muted)]">
                  {selectedWeek
                    ? 'Choose another week or return to the full archive.'
                    : filter === 'unsure'
                      ? 'Automatic detections that need a decision will appear here.'
                      : filter === 'dismissed'
                        ? 'Dismissed sessions stay out of totals until you restore them.'
                        : 'Try another filter or record a new session.'}
                </p>
                {selectedWeek && (
                  <button
                    type="button"
                    className="btn-secondary mt-3 min-h-11 px-4 py-2 text-xs"
                    onClick={() => setSelectedWeek(null)}
                  >
                    All weeks
                  </button>
                )}
              </div>
            )}

          {!listError && moreError && (
            <div className="card p-3 text-center" role="alert">
              <p className="text-sm font-semibold text-[var(--foreground)]">
                Could not load older walks
              </p>
              <p className="mt-1 break-words text-xs text-[var(--muted)]">{moreError}</p>
            </div>
          )}

          {!listError && !listLoading && hasMore[activeStatus] && activeRows.length > 0 && (
            <div className="flex justify-center">
              <button
                type="button"
                className="btn-secondary min-h-11 px-4 py-2 text-xs"
                disabled={loadingMore}
                onClick={() => void loadMore()}
              >
                {loadingMore ? 'Loading…' : 'Load more'}
              </button>
            </div>
          )}

          {!listLoading && !listError && lists[activeStatus] !== null && activeRows.length > 0 && (
            <p className="text-center text-[11px] text-[var(--muted)]" aria-live="polite">
              {hasMore[activeStatus]
                ? `Newest ${activeRows.length} shown — older walks available below`
                : `${activeRows.length} ${activeRows.length === 1 ? 'session' : 'sessions'} in this view`}
            </p>
          )}
        </div>
      </section>
    </section>
  );
}
