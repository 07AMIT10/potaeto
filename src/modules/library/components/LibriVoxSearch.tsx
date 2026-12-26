'use client';

import { useState } from 'react';
import { formatDuration } from '@/modules/library/lib/format';
import type { LibraryApi } from '@/modules/library/lib/api';
import type { ImportJob, LibriVoxResult } from '@/modules/library/lib/types';

export interface LibriVoxSearchProps {
  api: LibraryApi;
  onQueued?: (job: ImportJob) => void;
}

/** Search the LibriVox catalog through the core and queue a download. */
export function LibriVoxSearch({ api, onQueued }: LibriVoxSearchProps) {
  const [query, setQuery] = useState('');
  const [results, setResults] = useState<LibriVoxResult[] | null>(null);
  const [searching, setSearching] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [importingId, setImportingId] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const search = async (event: React.FormEvent) => {
    event.preventDefault();
    const q = query.trim();
    if (!q) return;
    setSearching(true);
    setError(null);
    setNotice(null);
    try {
      setResults(await api.searchLibriVox(q));
    } catch (err) {
      setResults(null);
      setError(
        err instanceof Error && err.message.includes('librivox_unavailable')
          ? 'LibriVox is unavailable right now. Try again in a minute.'
          : err instanceof Error
            ? err.message
            : 'LibriVox search failed',
      );
    } finally {
      setSearching(false);
    }
  };

  const importBook = async (result: LibriVoxResult) => {
    setImportingId(result.remoteId);
    setError(null);
    setNotice(null);
    try {
      const job = await api.importLibriVox(result.remoteId);
      setNotice(`Queued “${result.title}”. Follow the progress below.`);
      onQueued?.(job);
    } catch (err) {
      setError(
        err instanceof Error && err.message.includes('import_in_progress')
          ? 'That book is already being imported.'
          : err instanceof Error
            ? err.message
            : 'Could not queue that import',
      );
    } finally {
      setImportingId(null);
    }
  };

  return (
    <section className="card p-4 sm:p-5" aria-labelledby="librivox-heading">
      <h2 id="librivox-heading" className="text-sm font-semibold text-[var(--foreground)]">
        Add from LibriVox
      </h2>
      <p className="mt-0.5 text-[11px] text-[var(--muted)]">
        Public-domain audiobooks are downloaded by your core, never by this device.
      </p>

      <form className="mt-3 flex gap-2" onSubmit={search} role="search">
        <label htmlFor="librivox-search" className="sr-only">
          Search LibriVox
        </label>
        <input
          id="librivox-search"
          type="search"
          className="input-field min-w-0 flex-1"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder="Title or author"
          autoComplete="off"
        />
        <button type="submit" className="btn-primary px-4 py-2 text-xs" disabled={searching || !query.trim()}>
          {searching ? 'Searching…' : 'Search'}
        </button>
      </form>

      {notice && (
        <p className="mt-3 rounded-xl bg-emerald-500/10 px-3 py-2 text-xs text-emerald-700" role="status">
          {notice}
        </p>
      )}
      {error && (
        <p className="mt-3 break-words rounded-xl bg-red-500/10 px-3 py-2 text-xs text-red-700" role="alert">
          {error}
        </p>
      )}

      {searching && (
        <p className="mt-4 text-center text-xs text-[var(--muted)]" aria-busy="true">
          Searching LibriVox…
        </p>
      )}

      {!searching && results !== null && results.length === 0 && (
        <p className="mt-4 text-center text-xs text-[var(--muted)]">
          No LibriVox recordings found for “{query.trim()}”. Try another title or author.
        </p>
      )}

      {!searching && results !== null && results.length > 0 && (
        <ul className="mt-3 divide-y divide-[var(--card-border)]">
          {results.map((result) => (
            <li key={result.remoteId} className="flex items-center gap-3 py-3">
              <div className="min-w-0 flex-1">
                <p className="truncate text-xs font-semibold text-[var(--foreground)]">{result.title}</p>
                <p className="truncate text-[11px] text-[var(--muted)]">
                  {result.author || 'Unknown author'}
                  {result.chapterCount > 0 ? ` · ${result.chapterCount} chapters` : ''}
                  {result.durationSeconds > 0 ? ` · ${formatDuration(result.durationSeconds)}` : ''}
                </p>
              </div>
              <button
                type="button"
                className="btn-secondary shrink-0 px-3 py-1.5 text-xs"
                onClick={() => void importBook(result)}
                disabled={importingId !== null}
              >
                {importingId === result.remoteId ? 'Queueing…' : 'Import'}
              </button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
