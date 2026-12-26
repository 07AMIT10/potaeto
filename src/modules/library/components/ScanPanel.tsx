'use client';

import { useState } from 'react';
import type { LibraryApi } from '@/modules/library/lib/api';
import type { ImportJob } from '@/modules/library/lib/types';

export interface ScanPanelProps {
  api: LibraryApi;
  onQueued?: (job: ImportJob) => void;
}

/** Ask the core to scan folders it can already read (no browser file access). */
export function ScanPanel({ api, onQueued }: ScanPanelProps) {
  const [roots, setRoots] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    const parsed = roots
      .split(/[\n,]+/)
      .map((root) => root.trim())
      .filter(Boolean);
    if (parsed.length === 0) {
      setError('Add at least one folder path.');
      return;
    }
    setSubmitting(true);
    setError(null);
    setNotice(null);
    try {
      const job = await api.scanLibrary(parsed);
      setNotice('Scan queued. New books appear in your library when it finishes.');
      setRoots('');
      onQueued?.(job);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not queue the scan');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <section className="card p-4 sm:p-5" aria-labelledby="scan-heading">
      <h2 id="scan-heading" className="text-sm font-semibold text-[var(--foreground)]">
        Scan a folder on the core
      </h2>
      <p className="mt-0.5 text-[11px] text-[var(--muted)]">
        Enter folders the core can read. Paths are sent to your own server and are never shown in
        this browser.
      </p>

      <form className="mt-3 space-y-2" onSubmit={submit}>
        <label htmlFor="scan-roots" className="label">
          Folder paths
        </label>
        <textarea
          id="scan-roots"
          className="input-field min-h-[72px] w-full font-mono text-xs"
          value={roots}
          onChange={(event) => setRoots(event.target.value)}
          placeholder={'/audiobooks\n/media/books'}
          spellCheck={false}
        />
        <p className="text-[11px] text-[var(--muted)]">One path per line, or separate with commas.</p>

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

        <button type="submit" className="btn-primary px-4 py-2 text-xs" disabled={submitting}>
          {submitting ? 'Queueing…' : 'Scan folders'}
        </button>
      </form>
    </section>
  );
}
