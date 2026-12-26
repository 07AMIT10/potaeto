'use client';

import Link from 'next/link';
import { useEffect, useMemo, useRef, useState } from 'react';
import { resolveCoreBaseUrl } from '@/lib/core/config';
import {
  fetchNoteAudioBlob,
  getNoteAudioAuthHeaders,
  parseNoteAudioSegments,
  parseNoteWearableSessionId,
  stripNoteAudioMetadata,
  type NoteAudioSegment,
} from '@/modules/notes/lib/audio';
import type { Note, NotePatchInput } from '@/modules/notes/lib/types';

export interface NoteCardProps {
  note: Note;
  /** True while a request for this note is in flight. */
  busy?: boolean;
  /** Optional authenticated WAV fetcher; defaults to Core config + auth headers. */
  loadAudioBlob?: (clipId: string) => Promise<Blob>;
  onConfirm: (id: string, patch?: NotePatchInput) => void | Promise<void>;
  onArchive: (id: string) => void | Promise<void>;
  onDiscard: (id: string) => void | Promise<void>;
  onSave: (id: string, patch: NotePatchInput) => void | Promise<void>;
}

const STATUS_STYLES: Record<Note['status'], string> = {
  draft: 'bg-amber-500/10 text-amber-700',
  confirmed: 'bg-emerald-500/10 text-emerald-700',
  archived: 'bg-slate-500/10 text-slate-600',
};

const STATUS_LABELS: Record<Note['status'], string> = {
  draft: 'Draft',
  confirmed: 'Confirmed',
  archived: 'Archived',
};

function formatDate(value: string): string {
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  return parsed.toLocaleDateString(undefined, {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
  });
}

function parseTags(value: string): string[] {
  return value
    .split(',')
    .map((tag) => tag.trim())
    .filter(Boolean);
}

function formatSegmentMeta(segment: NoteAudioSegment): string {
  return [segment.label, segment.durationLabel, segment.sampleRateLabel]
    .filter(Boolean)
    .join(' · ');
}

/** One note with status-aware actions and an inline editor. */
export function NoteCard({
  note,
  busy = false,
  loadAudioBlob,
  onConfirm,
  onArchive,
  onDiscard,
  onSave,
}: NoteCardProps) {
  const [editing, setEditing] = useState(false);
  const [title, setTitle] = useState(note.title);
  const [quote, setQuote] = useState(note.quote);
  const [body, setBody] = useState(note.body);
  const [tags, setTags] = useState(note.tags.join(', '));
  const [anchorLabel, setAnchorLabel] = useState(note.anchorLabel ?? '');
  const [error, setError] = useState<string | null>(null);

  const [loadingClipId, setLoadingClipId] = useState<string | null>(null);
  const [playingClipId, setPlayingClipId] = useState<string | null>(null);
  const [playingUrl, setPlayingUrl] = useState<string | null>(null);
  const [audioError, setAudioError] = useState<string | null>(null);

  const activeObjectUrlRef = useRef<string | null>(null);
  const requestTokenRef = useRef(0);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (activeObjectUrlRef.current) {
        URL.revokeObjectURL(activeObjectUrlRef.current);
        activeObjectUrlRef.current = null;
      }
    };
  }, []);

  const audioSegments = useMemo(() => parseNoteAudioSegments(note.body), [note.body]);
  const sessionId = useMemo(() => parseNoteWearableSessionId(note.body), [note.body]);
  const hasVoiceRecording = note.anchorType === 'audio' || audioSegments.length > 0;
  const displayBody = useMemo(
    () => (hasVoiceRecording ? stripNoteAudioMetadata(note.body) : note.body),
    [hasVoiceRecording, note.body],
  );

  async function handlePlaySegment(clipId: string) {
    const token = ++requestTokenRef.current;
    setLoadingClipId(clipId);
    setAudioError(null);
    try {
      const blob = loadAudioBlob
        ? await loadAudioBlob(clipId)
        : await fetchNoteAudioBlob(resolveCoreBaseUrl(), getNoteAudioAuthHeaders(), clipId);
      const nextUrl = URL.createObjectURL(blob);
      if (!mountedRef.current || requestTokenRef.current !== token) {
        URL.revokeObjectURL(nextUrl);
        return;
      }
      const previousUrl = activeObjectUrlRef.current;
      activeObjectUrlRef.current = nextUrl;
      setPlayingClipId(clipId);
      setPlayingUrl(nextUrl);
      if (previousUrl) {
        URL.revokeObjectURL(previousUrl);
      }
    } catch (err) {
      if (!mountedRef.current || requestTokenRef.current !== token) {
        return;
      }
      if (activeObjectUrlRef.current) {
        URL.revokeObjectURL(activeObjectUrlRef.current);
        activeObjectUrlRef.current = null;
      }
      setPlayingClipId(null);
      setPlayingUrl(null);
      setAudioError(
        err instanceof Error && err.message
          ? err.message
          : 'Could not load voice recording.',
      );
    } finally {
      if (mountedRef.current && requestTokenRef.current === token) {
        setLoadingClipId(null);
      }
    }
  }

  const label = note.title || note.quote.slice(0, 40);

  function beginEdit() {
    setTitle(note.title);
    setQuote(note.quote);
    setBody(note.body);
    setTags(note.tags.join(', '));
    setAnchorLabel(note.anchorLabel ?? '');
    setError(null);
    setEditing(true);
  }

  async function save() {
    if (!quote.trim()) {
      setError('The quote cannot be empty.');
      return;
    }
    setError(null);
    await onSave(note.id, {
      title,
      quote,
      body,
      tags: parseTags(tags),
      anchorLabel: anchorLabel.trim(),
    });
    setEditing(false);
  }

  if (editing) {
    return (
      <article className="card p-4" aria-label={`Edit note ${note.id}`}>
        <form
          className="flex flex-col gap-3"
          onSubmit={(event) => {
            event.preventDefault();
            void save();
          }}
        >
          <div>
            <label htmlFor={`note-title-${note.id}`} className="text-xs font-semibold text-[var(--muted)]">
              Title
            </label>
            <input
              id={`note-title-${note.id}`}
              value={title}
              onChange={(event) => setTitle(event.target.value)}
              className="input-field mt-1 w-full"
              aria-label="Note title"
            />
          </div>
          <div>
            <label htmlFor={`note-quote-${note.id}`} className="text-xs font-semibold text-[var(--muted)]">
              Quote
            </label>
            <textarea
              id={`note-quote-${note.id}`}
              value={quote}
              onChange={(event) => setQuote(event.target.value)}
              className="input-field mt-1 min-h-24 w-full"
              aria-label="Note quote"
              required
            />
          </div>
          <div>
            <label htmlFor={`note-body-${note.id}`} className="text-xs font-semibold text-[var(--muted)]">
              Body
            </label>
            <textarea
              id={`note-body-${note.id}`}
              value={body}
              onChange={(event) => setBody(event.target.value)}
              className="input-field mt-1 min-h-16 w-full"
              aria-label="Note body"
            />
          </div>
          <div className="grid gap-3 sm:grid-cols-2">
            <div>
              <label htmlFor={`note-tags-${note.id}`} className="text-xs font-semibold text-[var(--muted)]">
                Tags
              </label>
              <input
                id={`note-tags-${note.id}`}
                value={tags}
                onChange={(event) => setTags(event.target.value)}
                className="input-field mt-1 w-full"
                placeholder="comma, separated"
                aria-label="Note tags"
              />
            </div>
            <div>
              <label
                htmlFor={`note-anchor-${note.id}`}
                className="text-xs font-semibold text-[var(--muted)]"
              >
                Anchor label
              </label>
              <input
                id={`note-anchor-${note.id}`}
                value={anchorLabel}
                onChange={(event) => setAnchorLabel(event.target.value)}
                className="input-field mt-1 w-full"
                placeholder="Optional context"
                aria-label="Anchor label"
              />
            </div>
          </div>
          {error && (
            <p className="text-xs text-red-600" role="alert">
              {error}
            </p>
          )}
          <div className="flex flex-wrap gap-2">
            <button type="submit" className="btn-primary px-3 py-1.5 text-xs" disabled={busy}>
              Save changes
            </button>
            <button
              type="button"
              className="btn-secondary px-3 py-1.5 text-xs"
              onClick={() => setEditing(false)}
            >
              Cancel editing
            </button>
          </div>
        </form>
      </article>
    );
  }

  return (
    <article className="card flex flex-col gap-3 p-4">
      <header className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          {note.title && (
            <h2 className="truncate text-sm font-semibold text-[var(--foreground)]">
              {note.title}
            </h2>
          )}
          <div className="mt-1 flex flex-wrap items-center gap-1.5">
            <span
              className={`rounded-full px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${STATUS_STYLES[note.status]}`}
            >
              {STATUS_LABELS[note.status]}
            </span>
            <span className="rounded-full bg-potato-500/10 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-potato-600">
              {note.source}
            </span>
            {note.anchorLabel && (
              <span className="rounded-full bg-sky-500/10 px-2 py-0.5 text-[10px] font-semibold text-sky-700">
                {note.anchorLabel}
              </span>
            )}
          </div>
        </div>
        <time
          dateTime={note.capturedAt}
          className="text-[11px] text-[var(--muted)]"
        >
          {formatDate(note.capturedAt)}
        </time>
      </header>

      <blockquote className="whitespace-pre-wrap break-words border-l-2 border-potato-500/50 pl-3 text-sm italic text-[var(--foreground)]">
        {note.quote}
      </blockquote>

      {hasVoiceRecording && (
        <section
          className="flex flex-col gap-2 rounded-xl border border-[var(--card-border)] bg-[var(--background)] p-3"
          aria-label="Voice recording"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-xs font-semibold text-[var(--foreground)]">
              Voice recording
            </span>
            {sessionId && (
              <Link
                href="/wearables"
                className="rounded text-xs font-medium text-potato-600 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-potato-400 dark:text-potato-400"
              >
                Open in Wearables
              </Link>
            )}
          </div>

          {audioSegments.length > 0 ? (
            <ul className="flex flex-col gap-1.5" aria-label="Voice recording segments">
              {audioSegments.map((segment) => {
                const isLoading = loadingClipId === segment.clipId;
                const isActive = playingClipId === segment.clipId && playingUrl !== null;
                return (
                  <li
                    key={segment.clipId}
                    className={`flex flex-wrap items-center justify-between gap-2 rounded-lg border px-2.5 py-1.5 ${
                      isActive
                        ? 'border-potato-500/50 bg-[var(--card)]'
                        : 'border-[var(--card-border)] bg-[var(--card)]'
                    }`}
                  >
                    <span className="text-xs text-[var(--muted)]">
                      {formatSegmentMeta(segment)}
                    </span>
                    <button
                      type="button"
                      className="btn-secondary min-h-[44px] shrink-0 px-3 py-1.5 text-xs focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-potato-400 sm:min-h-8 [@media(pointer:coarse)]:min-h-[44px]"
                      aria-label={`Play ${segment.label} of watch voice note`}
                      aria-busy={isLoading}
                      disabled={isLoading}
                      onClick={() => void handlePlaySegment(segment.clipId)}
                    >
                      {isLoading ? 'Loading…' : 'Play WAV'}
                    </button>
                  </li>
                );
              })}
            </ul>
          ) : (
            <p className="text-xs text-[var(--muted)]">
              Audio attachment not available inline.
            </p>
          )}

          {playingUrl && (
            <audio
              key={playingClipId ?? playingUrl}
              controls
              autoPlay
              src={playingUrl}
              className="w-full"
              aria-label="Voice recording audio player"
            />
          )}

          {audioError && (
            <p className="text-xs text-red-600 dark:text-red-400" role="alert">
              {audioError}
            </p>
          )}
        </section>
      )}

      {displayBody && (
        <p className="whitespace-pre-wrap break-words text-xs text-[var(--muted)]">
          {displayBody}
        </p>
      )}

      {note.tags.length > 0 && (
        <ul className="flex flex-wrap gap-1.5" aria-label="Note tags">
          {note.tags.map((tag) => (
            <li
              key={tag}
              className="rounded-full bg-[var(--card-border)] px-2 py-0.5 text-[11px] text-[var(--muted)]"
            >
              #{tag}
            </li>
          ))}
        </ul>
      )}

      {note.confirmedAt && (
        <p className="text-[11px] text-[var(--muted)]">
          Confirmed {formatDate(note.confirmedAt)}
        </p>
      )}

      <footer className="flex flex-wrap gap-2 pt-1">
        {note.status === 'draft' && (
          <>
            <button
              type="button"
              className="btn-primary px-3 py-1.5 text-xs"
              aria-label={`Confirm note ${note.id}`}
              disabled={busy}
              onClick={() => void onConfirm(note.id)}
            >
              Confirm
            </button>
            <button
              type="button"
              className="btn-secondary px-3 py-1.5 text-xs"
              aria-label={`Edit note ${note.id}`}
              disabled={busy}
              onClick={beginEdit}
            >
              Edit
            </button>
            <button
              type="button"
              className="btn-secondary px-3 py-1.5 text-xs text-red-600"
              aria-label={`Discard note ${note.id}`}
              disabled={busy}
              onClick={() => void onDiscard(note.id)}
            >
              Discard
            </button>
          </>
        )}
        {note.status === 'confirmed' && (
          <>
            <button
              type="button"
              className="btn-secondary px-3 py-1.5 text-xs"
              aria-label={`Edit note ${note.id}`}
              disabled={busy}
              onClick={beginEdit}
            >
              Edit
            </button>
            <button
              type="button"
              className="btn-secondary px-3 py-1.5 text-xs"
              aria-label={`Archive note ${note.id}`}
              disabled={busy}
              onClick={() => void onArchive(note.id)}
            >
              Archive
            </button>
          </>
        )}
      </footer>
    </article>
  );
}
