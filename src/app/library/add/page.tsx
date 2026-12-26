'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import { useCore } from '@/components/providers/CoreProvider';
import { ImportPanel } from '@/modules/library/components/ImportPanel';
import { LibriVoxSearch } from '@/modules/library/components/LibriVoxSearch';
import { ScanPanel } from '@/modules/library/components/ScanPanel';
import { UploadForm } from '@/modules/library/components/UploadForm';
import { LibraryApi } from '@/modules/library/lib/api';
import type { LibraryStatus } from '@/modules/library/lib/types';

function statusLine(status: LibraryStatus | null, error: string | null): string {
  if (error) return 'Core status unavailable. Imports may still work.';
  if (!status) return 'Checking core capabilities…';
  if (!status.enabled) return 'The audiobook library is disabled on this core.';
  if (!status.capabilities.canProbe) {
    return 'Audio probing is unavailable on the core; some imports may be skipped.';
  }
  if (!status.capabilities.canTranscode) {
    return 'Transcoding is unavailable (ffmpeg missing); M4B/HLS variants will not be created.';
  }
  return 'Transcoding and probing are ready on the core.';
}

function AddPageContent() {
  const { client, booted, online, agent } = useCore();
  const api = useMemo(() => new LibraryApi(client), [client]);

  const [status, setStatus] = useState<LibraryStatus | null>(null);
  const [statusError, setStatusError] = useState<string | null>(null);
  const [refreshKey, setRefreshKey] = useState(0);

  const loadStatus = useCallback(async () => {
    try {
      setStatus(await api.getStatus());
      setStatusError(null);
    } catch (err) {
      setStatusError(err instanceof Error ? err.message : 'Status unavailable');
    }
  }, [api]);

  useEffect(() => {
    void loadStatus();
  }, [loadStatus]);

  const onQueued = useCallback(() => setRefreshKey((key) => key + 1), []);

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
            ? 'Pair this device before importing audiobooks.'
            : 'Reconnect to add books to your library.'}
        </p>
        <div className="mt-6 flex flex-col items-center gap-3">
          <Link href="/pair" className="btn-primary px-6 py-3">
            Pair this device
          </Link>
          <Link href="/library" className="btn-secondary px-6 py-3">
            Back to library
          </Link>
        </div>
      </main>
    );
  }

  const warning = statusError || (status && !status.capabilities.canTranscode);

  return (
    <main className="min-h-screen flex flex-col max-w-4xl mx-auto w-full px-3 sm:px-6 py-4 sm:py-6 pt-safe pb-safe">
      <nav className="flex items-center justify-between pb-4 sm:pb-6 border-b border-[var(--card-border)] mb-4 sm:mb-6">
        <div className="flex items-center gap-2">
          <Link href="/" className="text-xl font-bold text-potato-600 hover:opacity-80 transition-opacity">
            Potaeto
          </Link>
          <span className="text-[var(--muted)]">/</span>
          <Link href="/library" className="text-sm font-semibold text-[var(--muted)] hover:text-potato-600">
            Audiobooks
          </Link>
          <span className="text-[var(--muted)]">/</span>
          <span className="text-sm font-semibold text-[var(--foreground)]">Add</span>
        </div>
        <Link href="/library" className="btn-secondary text-xs px-3 py-1.5">
          Done
        </Link>
      </nav>

      <header className="mb-4">
        <h1 className="text-2xl font-bold tracking-tight text-[var(--foreground)]">Add audiobooks</h1>
        <p className="mt-1 text-sm text-[var(--muted)]">
          Search the public-domain catalog, scan folders on the core, or upload your own recording.
        </p>
        <p
          className={`mt-3 rounded-xl px-3 py-2 text-xs ${
            warning
              ? 'bg-amber-500/10 text-amber-700'
              : 'bg-emerald-500/10 text-emerald-700'
          }`}
          role={warning ? 'status' : undefined}
        >
          {statusLine(status, statusError)}
          {status ? (
            <span className="ml-1 text-[var(--muted)]">
              {status.workCount} {status.workCount === 1 ? 'book' : 'books'} in your library.
            </span>
          ) : null}
        </p>
      </header>

      <div className="grid gap-4 lg:grid-cols-2">
        <LibriVoxSearch api={api} onQueued={onQueued} />
        <ScanPanel api={api} onQueued={onQueued} />
        <div className="lg:col-span-2">
          <UploadForm api={api} onQueued={onQueued} />
        </div>
        <div className="lg:col-span-2">
          <ImportPanel api={api} refreshKey={refreshKey} />
        </div>
      </div>

      <footer className="mt-12 border-t border-[var(--card-border)] py-6 text-center text-xs text-[var(--muted)]">
        Imports run on your Potaeto core. This browser only shows status.
      </footer>
    </main>
  );
}

export default function AddBooksPage() {
  return <AddPageContent />;
}
