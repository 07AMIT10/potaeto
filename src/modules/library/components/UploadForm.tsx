'use client';

import { useRef, useState } from 'react';
import type { LibraryApi } from '@/modules/library/lib/api';
import type { ImportJob } from '@/modules/library/lib/types';

export interface UploadFormProps {
  api: LibraryApi;
  onQueued?: (job: ImportJob) => void;
}

const ACCEPT = 'audio/*,.m4b,.m4a,.mp3,.aac,.ogg,.opus,.flac,.wav';

function fileSizeLabel(bytes: number): string {
  if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(1)} GB`;
  if (bytes >= 1024 ** 2) return `${Math.round(bytes / 1024 ** 2)} MB`;
  return `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

/**
 * Upload one audio file (commonly a single long M4B/MP3).
 *
 * The file goes straight to the core; the core stages it, probes it, and
 * queues a transcode when needed.
 */
export function UploadForm({ api, onQueued }: UploadFormProps) {
  const inputRef = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState<File | null>(null);
  const [title, setTitle] = useState('');
  const [author, setAuthor] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!file) {
      setError('Choose an audio file first.');
      return;
    }
    setSubmitting(true);
    setError(null);
    setNotice(null);
    try {
      const job = await api.uploadBook({ file, title, author });
      setNotice(`Uploaded “${title.trim() || file.name}”. Processing continues on the core.`);
      setFile(null);
      setTitle('');
      setAuthor('');
      if (inputRef.current) inputRef.current.value = '';
      onQueued?.(job);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Upload failed');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <section className="card p-4 sm:p-5" aria-labelledby="upload-heading">
      <h2 id="upload-heading" className="text-sm font-semibold text-[var(--foreground)]">
        Upload an audio file
      </h2>
      <p className="mt-0.5 text-[11px] text-[var(--muted)]">
        A 12-hour single file is fine. Leave the title blank to use the filename.
      </p>

      <form className="mt-3 space-y-3" onSubmit={submit}>
        <div>
          <label htmlFor="upload-file" className="label">
            Audio file
          </label>
          <input
            ref={inputRef}
            id="upload-file"
            type="file"
            accept={ACCEPT}
            className="block w-full text-xs text-[var(--muted)] file:mr-3 file:rounded-lg file:border-0 file:bg-potato-500/10 file:px-3 file:py-2 file:text-xs file:font-semibold file:text-potato-600"
            onChange={(event) => {
              const selected = event.target.files?.[0] ?? null;
              setFile(selected);
              if (selected && !title) setTitle(selected.name.replace(/\.[^.]+$/, ''));
            }}
          />
          {file && (
            <p className="mt-1 text-[11px] text-[var(--muted)]">
              {file.name} · {fileSizeLabel(file.size)}
            </p>
          )}
        </div>

        <div className="grid gap-3 sm:grid-cols-2">
          <div>
            <label htmlFor="upload-title" className="label">
              Title
            </label>
            <input
              id="upload-title"
              className="input-field w-full"
              value={title}
              onChange={(event) => setTitle(event.target.value)}
              placeholder="Book title"
            />
          </div>
          <div>
            <label htmlFor="upload-author" className="label">
              Author
            </label>
            <input
              id="upload-author"
              className="input-field w-full"
              value={author}
              onChange={(event) => setAuthor(event.target.value)}
              placeholder="Author (optional)"
            />
          </div>
        </div>

        {notice && (
          <p className="rounded-xl bg-emerald-500/10 px-3 py-2 text-xs text-emerald-700" role="status">
            {notice}
          </p>
        )}
        {error && (
          <p className="break-words rounded-xl bg-red-500/10 px-3 py-2 text-xs text-red-700" role="alert">
            {error}
          </p>
        )}

        <div className="flex flex-wrap items-center gap-2">
          <button type="submit" className="btn-primary px-4 py-2 text-xs" disabled={submitting || !file}>
            {submitting ? 'Uploading…' : 'Upload book'}
          </button>
          {file && !submitting && (
            <span className="text-[11px] text-[var(--muted)]">
              Keep this screen open until the upload finishes.
            </span>
          )}
        </div>
      </form>
    </section>
  );
}
