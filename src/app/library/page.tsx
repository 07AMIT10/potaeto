'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import { useCore } from '@/components/providers/CoreProvider';
import { LibraryGrid } from '@/modules/library/components/LibraryGrid';
import { WorkCard } from '@/modules/library/components/WorkCard';
import { LibraryApi } from '@/modules/library/lib/api';
import type { WorkProgress, WorkSummary } from '@/modules/library/lib/types';

function LibraryPageContent() {
  const { client, booted, online, agent } = useCore();
  const api = useMemo(() => new LibraryApi(client), [client]);

  const [query, setQuery] = useState('');
  const [works, setWorks] = useState<WorkSummary[]>([]);
  const [progress, setProgress] = useState<WorkProgress[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(
    async (search: string) => {
      setLoading(true);
      setError(null);
      try {
        const [nextWorks, nextProgress] = await Promise.all([
          api.listWorks({ q: search, limit: 100 }),
          api.listProgress(50).catch(() => [] as WorkProgress[]),
        ]);
        setWorks(nextWorks);
        setProgress(nextProgress);
      } catch (err) {
        setError(err instanceof Error ? err.message : 'Failed to load your library');
      } finally {
        setLoading(false);
      }
    },
    [api],
  );

  useEffect(() => {
    const timer = setTimeout(() => {
      void load(query);
    }, query ? 250 : 0);
    return () => clearTimeout(timer);
  }, [load, query]);

  const progressByWork = useMemo(() => {
    const map: Record<string, WorkProgress> = {};
    for (const row of progress) {
      // Multi-file books have one progress row per chapter asset. Keep the
      // most recently updated row per work so a book appears only once.
      const existing = map[row.workId];
      if (!existing || (row.updatedAt ?? '') > (existing.updatedAt ?? '')) {
        map[row.workId] = row;
      }
    }
    return map;
  }, [progress]);

  const continueListening = useMemo(() => {
    if (query.trim()) return [];
    const byId = new Map(works.map((work) => [work.id, work]));
    return Object.values(progressByWork)
      .filter(
        (row) =>
          !row.finished &&
          row.positionSeconds + (row.chapterStartSeconds ?? 0) > 5 &&
          byId.has(row.workId),
      )
      .sort((a, b) => (b.updatedAt ?? '').localeCompare(a.updatedAt ?? ''))
      .slice(0, 6)
      .map((row) => ({ work: byId.get(row.workId) as WorkSummary, progress: row }));
  }, [progressByWork, query, works]);

  if (!booted) {
    return (
      <main className="min-h-screen flex flex-col items-center justify-center px-6">
        <div className="flex gap-1.5">
          <span className="typing-dot" />
          <span className="typing-dot" style={{ animationDelay: '150ms' }} />
          <span className="typing-dot" style={{ animationDelay: '300ms' }} />
        </div>
        <span className="sr-only">Connecting to your library…</span>
      </main>
    );
  }

  if (!agent) {
    return (
      <main className="min-h-screen flex flex-col items-center justify-center px-6 text-center">
        <span className="text-5xl mb-4" aria-hidden>
          🎧
        </span>
        <h1 className="text-2xl font-bold text-potato-600">
          {online ? 'Device not paired' : "You're offline"}
        </h1>
        <p className="mt-2 max-w-sm text-[var(--muted)]">
          {online
            ? 'Pair this device with Potaeto to browse and listen to your audiobooks.'
            : 'Reconnect to load your audiobooks and saved positions.'}
        </p>
        <div className="mt-6 flex flex-col items-center gap-3">
          <Link href="/pair" className="btn-primary px-6 py-3">
            Pair this device
          </Link>
          <Link href="/" className="btn-secondary px-6 py-3">
            Back home
          </Link>
        </div>
      </main>
    );
  }

  return (
    <main className="min-h-screen flex flex-col max-w-5xl mx-auto w-full px-3 sm:px-6 py-4 sm:py-6 pt-safe pb-safe">
      <nav className="flex items-center justify-between pb-4 sm:pb-6 border-b border-[var(--card-border)] mb-4 sm:mb-6">
        <div className="flex items-center gap-3">
          <Link href="/" className="text-xl font-bold text-potato-600 hover:opacity-80 transition-opacity">
            Potaeto
          </Link>
          <span className="text-[var(--muted)]">/</span>
          <span className="text-sm font-semibold text-[var(--foreground)]">Audiobooks</span>
        </div>
        <Link href="/library/add" className="btn-primary text-xs px-3 py-1.5">
          ＋ Add books
        </Link>
      </nav>

      <header className="mb-4 flex flex-col gap-3 sm:mb-6 sm:flex-row sm:items-end sm:justify-between">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-[var(--foreground)]">Your library</h1>
          <p className="mt-1 text-sm text-[var(--muted)]">
            Long books, chapters, and your place — synced across devices.
          </p>
        </div>
        <form
          className="flex w-full gap-2 sm:w-72"
          onSubmit={(event) => {
            event.preventDefault();
            void load(query);
          }}
          role="search"
        >
          <label htmlFor="library-search" className="sr-only">
            Search books
          </label>
          <input
            id="library-search"
            type="search"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="Search title or author"
            className="input-field min-w-0 flex-1"
            autoComplete="off"
          />
          {query && (
            <button
              type="button"
              className="btn-secondary px-3 py-2 text-xs"
              onClick={() => setQuery('')}
            >
              Clear
            </button>
          )}
        </form>
      </header>

      {continueListening.length > 0 && (
        <section className="mb-6" aria-labelledby="continue-heading">
          <div className="mb-2 flex items-baseline justify-between">
            <h2 id="continue-heading" className="text-sm font-semibold text-[var(--foreground)]">
              Continue listening
            </h2>
            <span className="text-[11px] text-[var(--muted)]">{continueListening.length} in progress</span>
          </div>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {continueListening.map(({ work, progress: row }) => (
              <WorkCard key={`continue-${work.id}`} work={work} progress={row} />
            ))}
          </div>
        </section>
      )}

      <section aria-labelledby="all-books-heading">
        <div className="mb-2 flex items-baseline justify-between">
          <h2 id="all-books-heading" className="text-sm font-semibold text-[var(--foreground)]">
            {query.trim() ? 'Search results' : 'All books'}
          </h2>
          {!loading && !error && works.length > 0 && (
            <span className="text-[11px] text-[var(--muted)]">
              {works.length} {works.length === 1 ? 'book' : 'books'}
            </span>
          )}
        </div>
        <LibraryGrid
          works={works}
          progressByWork={progressByWork}
          loading={loading}
          error={error}
          query={query}
          onRetry={() => void load(query)}
        />
      </section>

      <footer className="mt-12 border-t border-[var(--card-border)] py-6 text-center text-xs text-[var(--muted)]">
        Audiobooks stream from your Potaeto core. Positions stay on your paired devices.
      </footer>
    </main>
  );
}

export default function LibraryPage() {
  return <LibraryPageContent />;
}
