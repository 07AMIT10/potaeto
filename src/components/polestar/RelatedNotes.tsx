'use client';

import type { Note } from '@/lib/notes/types';

/**
 * Notes the user captured against one Polestar goal.
 *
 * The Notes API supports `anchor_type='goal'` / `anchor_id=<goal id>`; this
 * section is intentionally read-only. Editing and confirming stay in `/notes`
 * so there is one owner for the note lifecycle.
 */
export function RelatedNotes({ notes }: { notes: Note[] }) {
  if (notes.length === 0) return null;

  return (
    <section className="mt-8" aria-labelledby="related-notes-heading">
      <div className="mb-3 flex items-center justify-between gap-3">
        <h2
          id="related-notes-heading"
          className="text-sm font-semibold uppercase tracking-wide text-[var(--muted)]"
        >
          Related notes
        </h2>
        <span className="text-xs text-[var(--muted)]">
          {notes.length} captured
        </span>
      </div>
      <ul className="space-y-2.5">
        {notes.map((note) => (
          <li
            key={note.id}
            className="rounded-xl border border-[var(--card-border)] bg-[var(--card)] p-3"
          >
            {note.title ? (
              <div className="mb-1 text-xs font-semibold text-[var(--foreground)]">
                {note.title}
              </div>
            ) : null}
            <blockquote className="whitespace-pre-wrap break-words border-l-2 border-potato-500/50 pl-3 text-sm italic text-[var(--foreground)]">
              {note.quote}
            </blockquote>
            {note.body ? (
              <p className="mt-2 whitespace-pre-wrap break-words text-xs text-[var(--muted)]">
                {note.body}
              </p>
            ) : null}
            <div className="mt-2 flex flex-wrap items-center gap-2 text-[10px] uppercase tracking-wide text-[var(--muted)]">
              <span>{note.source}</span>
              <span aria-hidden>·</span>
              <span>{note.status}</span>
            </div>
          </li>
        ))}
      </ul>
    </section>
  );
}
