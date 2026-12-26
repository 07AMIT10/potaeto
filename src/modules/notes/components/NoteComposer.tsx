'use client';

import { useState } from 'react';
import type { NoteCreateInput } from '@/modules/notes/lib/types';

export interface NoteComposerProps {
  onSubmit: (input: NoteCreateInput) => void | Promise<void>;
  disabled?: boolean;
}

function parseTags(value: string): string[] {
  return value
    .split(',')
    .map((tag) => tag.trim())
    .filter(Boolean);
}

/** Manual note form: the quote is required, everything else is optional. */
export function NoteComposer({ onSubmit, disabled = false }: NoteComposerProps) {
  const [quote, setQuote] = useState('');
  const [title, setTitle] = useState('');
  const [body, setBody] = useState('');
  const [tags, setTags] = useState('');
  const [anchorLabel, setAnchorLabel] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  async function submit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!quote.trim()) {
      setError('Write the note text first.');
      return;
    }
    setError(null);
    setSaving(true);
    try {
      await onSubmit({
        quote,
        title: title.trim(),
        body: body.trim(),
        tags: parseTags(tags),
        anchorLabel: anchorLabel.trim() || null,
        source: 'manual',
      });
      setQuote('');
      setTitle('');
      setBody('');
      setTags('');
      setAnchorLabel('');
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not save the note.');
    } finally {
      setSaving(false);
    }
  }

  return (
    <form className="card flex flex-col gap-3 p-4" onSubmit={(event) => void submit(event)}>
      <div>
        <label htmlFor="note-composer-quote" className="text-xs font-semibold text-[var(--muted)]">
          Note text
        </label>
        <textarea
          id="note-composer-quote"
          value={quote}
          onChange={(event) => setQuote(event.target.value)}
          className="input-field mt-1 min-h-20 w-full"
          placeholder="Write a note in your own words…"
          aria-label="Note text"
          required
        />
      </div>

      <div className="grid gap-3 sm:grid-cols-2">
        <div>
          <label
            htmlFor="note-composer-title"
            className="text-xs font-semibold text-[var(--muted)]"
          >
            Title <span className="font-normal">(optional)</span>
          </label>
          <input
            id="note-composer-title"
            value={title}
            onChange={(event) => setTitle(event.target.value)}
            className="input-field mt-1 w-full"
            placeholder="Short label"
            aria-label="Note title"
          />
        </div>
        <div>
          <label
            htmlFor="note-composer-tags"
            className="text-xs font-semibold text-[var(--muted)]"
          >
            Tags <span className="font-normal">(comma separated)</span>
          </label>
          <input
            id="note-composer-tags"
            value={tags}
            onChange={(event) => setTags(event.target.value)}
            className="input-field mt-1 w-full"
            placeholder="idea, health"
            aria-label="Note tags"
          />
        </div>
      </div>

      <div>
        <label htmlFor="note-composer-body" className="text-xs font-semibold text-[var(--muted)]">
          Extra context <span className="font-normal">(optional)</span>
        </label>
        <textarea
          id="note-composer-body"
          value={body}
          onChange={(event) => setBody(event.target.value)}
          className="input-field mt-1 min-h-16 w-full"
          aria-label="Extra context"
        />
      </div>

      <div>
        <label
          htmlFor="note-composer-anchor"
          className="text-xs font-semibold text-[var(--muted)]"
        >
          Anchor label <span className="font-normal">(optional)</span>
        </label>
        <input
          id="note-composer-anchor"
          value={anchorLabel}
          onChange={(event) => setAnchorLabel(event.target.value)}
          className="input-field mt-1 w-full"
          placeholder="Example Project / Health"
          aria-label="Anchor label"
        />
      </div>

      {error && (
        <p className="text-xs text-red-600" role="alert">
          {error}
        </p>
      )}

      <div>
        <button
          type="submit"
          className="btn-primary px-4 py-2 text-xs"
          disabled={disabled || saving}
        >
          {saving ? 'Saving…' : 'Save draft'}
        </button>
      </div>
    </form>
  );
}
