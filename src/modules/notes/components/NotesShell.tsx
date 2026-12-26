'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
import { useCore } from '@/components/providers/CoreProvider';
import { resolveCoreBaseUrl } from '@/lib/core/config';
import { NotesApi } from '@/modules/notes/lib/api';
import { fetchNoteAudioBlob, getNoteAudioAuthHeaders } from '@/modules/notes/lib/audio';
import type {
  Note,
  NoteCounts,
  NoteCreateInput,
  NotePatchInput,
  NoteSource,
  NoteStatus,
} from '@/modules/notes/lib/types';
import { NoteCard } from './NoteCard';
import { NoteComposer } from './NoteComposer';

type Tab = NoteStatus | 'all';

const EMPTY_COUNTS: NoteCounts = { draft: 0, confirmed: 0, archived: 0 };

const TABS: Array<{ id: Tab; label: string }> = [
  { id: 'draft', label: 'Drafts' },
  { id: 'confirmed', label: 'Confirmed' },
  { id: 'all', label: 'All' },
];

const SOURCES: Array<{ id: NoteSource | ''; label: string }> = [
  { id: '', label: 'All sources' },
  { id: 'voice', label: 'Voice' },
  { id: 'chat', label: 'Chat' },
  { id: 'manual', label: 'Manual' },
  { id: 'kindle', label: 'Kindle' },
  { id: 'audio', label: 'Audio' },
  { id: 'import', label: 'Import' },
];

function total(counts: NoteCounts): number {
  return counts.draft + counts.confirmed + counts.archived;
}

function tabCount(counts: NoteCounts, tab: Tab): number {
  return tab === 'all' ? total(counts) : counts[tab];
}

/** The notes inbox: composer, debounced search, tabs, source filter, and list. */
export function NotesShell() {
  const { client } = useCore();
  const api = useMemo(() => new NotesApi(client), [client]);
  const baseUrl =
    typeof client?.getBaseUrl === 'function'
      ? client.getBaseUrl()
      : resolveCoreBaseUrl();
  const loadAudioBlob = useCallback(
    (clipId: string) =>
      fetchNoteAudioBlob(baseUrl, getNoteAudioAuthHeaders(), clipId),
    [baseUrl],
  );

  const [tab, setTab] = useState<Tab>('draft');
  const [source, setSource] = useState<NoteSource | ''>('');
  const [query, setQuery] = useState('');
  const [debouncedQuery, setDebouncedQuery] = useState('');
  const [notes, setNotes] = useState<Note[]>([]);
  const [counts, setCounts] = useState<NoteCounts>(EMPTY_COUNTS);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);

  useEffect(() => {
    const timer = setTimeout(() => setDebouncedQuery(query), 250);
    return () => clearTimeout(timer);
  }, [query]);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const result = await api.list({
        status: tab,
        source: source || undefined,
        q: debouncedQuery || undefined,
        limit: 100,
      });
      setNotes(result.notes);
      setCounts(result.counts);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not load your notes.');
    } finally {
      setLoading(false);
    }
  }, [api, tab, source, debouncedQuery]);

  useEffect(() => {
    void load();
  }, [load]);

  const handleCreate = useCallback(
    async (input: NoteCreateInput) => {
      await api.create(input);
      if (tab === 'draft') {
        await load();
      } else {
        // A new note is always a draft, so show the inbox where it landed.
        setTab('draft');
      }
    },
    [api, load, tab],
  );

  const withBusy = useCallback(
    async (noteId: string, action: () => Promise<unknown>) => {
      setBusyId(noteId);
      setError(null);
      try {
        await action();
        await load();
      } catch (err) {
        setError(err instanceof Error ? err.message : 'Could not update the note.');
      } finally {
        setBusyId(null);
      }
    },
    [load],
  );

  const handleConfirm = useCallback(
    (noteId: string, patch?: NotePatchInput) =>
      withBusy(noteId, () => api.confirm(noteId, patch)),
    [api, withBusy],
  );

  const handleArchive = useCallback(
    (noteId: string) => withBusy(noteId, () => api.archive(noteId)),
    [api, withBusy],
  );

  const handleDiscard = useCallback(
    (noteId: string) => withBusy(noteId, () => api.remove(noteId)),
    [api, withBusy],
  );

  const handleSave = useCallback(
    (noteId: string, patch: NotePatchInput) =>
      withBusy(noteId, () => api.update(noteId, patch)),
    [api, withBusy],
  );

  const showEmpty = !loading && !error && notes.length === 0;

  return (
    <section className="flex flex-col gap-5" aria-label="Notes inbox">
      <div>
        <h1 className="text-2xl font-bold tracking-tight text-[var(--foreground)]">
          Notes
        </h1>
        <p className="mt-1 text-sm text-[var(--muted)]">
          Capture your exact words as a draft, then confirm what you want to keep.
        </p>
      </div>

      <NoteComposer onSubmit={handleCreate} />

      <div className="flex flex-col gap-3">
        <form
          role="search"
          className="flex w-full gap-2"
          onSubmit={(event) => event.preventDefault()}
        >
          <label htmlFor="notes-search" className="sr-only">
            Search notes
          </label>
          <input
            id="notes-search"
            type="search"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="Search quote, title, or body"
            className="input-field min-w-0 flex-1"
            aria-label="Search notes"
            autoComplete="off"
          />
          {query && (
            <button
              type="button"
              className="btn-secondary px-3 py-2 text-xs"
              onClick={() => setQuery('')}
              aria-label="Clear search"
            >
              Clear
            </button>
          )}
        </form>

        <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
          <div
            className="flex items-center gap-1 rounded-xl border border-[var(--card-border)] bg-[var(--card-bg)] p-1"
            role="tablist"
            aria-label="Note status"
          >
            {TABS.map((entry) => {
              const active = tab === entry.id;
              return (
                <button
                  key={entry.id}
                  type="button"
                  role="tab"
                  aria-selected={active}
                  className={`flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-semibold transition-all ${
                    active
                      ? 'bg-potato-600 text-white shadow-sm'
                      : 'text-[var(--muted)] hover:text-[var(--foreground)]'
                  }`}
                  onClick={() => setTab(entry.id)}
                >
                  <span>{entry.label}</span>
                  <span
                    className={`rounded-full px-1.5 text-[10px] ${
                      active ? 'bg-white/20' : 'bg-[var(--card-border)]'
                    }`}
                  >
                    {tabCount(counts, entry.id)}
                  </span>
                </button>
              );
            })}
          </div>

          <label className="flex items-center gap-2 text-xs text-[var(--muted)]">
            <span className="sr-only">Filter by source</span>
            <select
              value={source}
              onChange={(event) => setSource(event.target.value as NoteSource | '')}
              className="input-field px-3 py-1.5 text-xs"
              aria-label="Filter by source"
            >
              {SOURCES.map((entry) => (
                <option key={entry.id || 'all'} value={entry.id}>
                  {entry.label}
                </option>
              ))}
            </select>
          </label>
        </div>
      </div>

      {error && (
        <div className="card p-4 text-center" role="alert">
          <p className="text-sm font-semibold text-[var(--foreground)]">
            Could not load your notes
          </p>
          <p className="mt-1 break-words text-xs text-[var(--muted)]">{error}</p>
          <button
            type="button"
            className="btn-secondary mt-3 px-4 py-2 text-xs"
            onClick={() => void load()}
          >
            Try again
          </button>
        </div>
      )}

      {showEmpty && (
        <div className="card p-8 text-center">
          <p className="text-3xl" aria-hidden>
            📝
          </p>
          <h2 className="mt-2 text-sm font-semibold text-[var(--foreground)]">
            No notes yet
          </h2>
          <p className="mx-auto mt-1 max-w-sm text-xs text-[var(--muted)]">
            {query.trim()
              ? `Nothing matches “${query.trim()}” in this view.`
              : tab === 'draft'
                ? 'Say “note that…” in chat or write one above. Drafts wait here until you confirm them.'
                : 'Confirm a draft to keep it, or switch to Drafts to see what is waiting.'}
          </p>
        </div>
      )}

      {loading && notes.length === 0 && !error && (
        <p className="py-6 text-center text-xs text-[var(--muted)]" aria-busy="true">
          Loading notes…
        </p>
      )}

      {notes.length > 0 && (
        <ul className="flex flex-col gap-3" aria-label="Notes">
          {notes.map((note) => (
            <li key={note.id}>
              <NoteCard
                note={note}
                busy={busyId !== null}
                loadAudioBlob={loadAudioBlob}
                onConfirm={handleConfirm}
                onArchive={handleArchive}
                onDiscard={handleDiscard}
                onSave={handleSave}
              />
            </li>
          ))}
        </ul>
      )}

      {!loading && !error && notes.length > 0 && (
        <p className="text-center text-[11px] text-[var(--muted)]">
          {notes.length} {notes.length === 1 ? 'note' : 'notes'} in this view
        </p>
      )}
    </section>
  );
}
