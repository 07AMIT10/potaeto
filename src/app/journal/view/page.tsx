'use client';

import { Suspense } from 'react';
import Link from 'next/link';
import { useSearchParams } from 'next/navigation';
import { EntryDetail } from '@/modules/journal/components/EntryDetail';

/**
 * Entry detail as a static query-param page (`/journal/view?entry=<id>`).
 *
 * Entry ids are runtime user data and can never be enumerated at build
 * time, so a dynamic segment cannot satisfy `output: 'export'` (an empty
 * `generateStaticParams()` fails the build). The id therefore travels in
 * the query string and is read client-side; `useSearchParams` requires
 * the Suspense boundary below in production builds (Next docs:
 * missing-suspense-with-csr-bailout).
 */

function EntryFallback() {
  return (
    <main className="mx-auto flex min-h-[40vh] w-full max-w-3xl flex-col items-center justify-center px-6">
      <div className="flex gap-1.5">
        <span className="typing-dot" />
        <span className="typing-dot" style={{ animationDelay: '150ms' }} />
        <span className="typing-dot" style={{ animationDelay: '300ms' }} />
      </div>
      <span className="sr-only">Loading entry…</span>
    </main>
  );
}

function JournalEntryContent() {
  const searchParams = useSearchParams();
  const entryId = searchParams?.get('entry') ?? '';

  return (
    <div className="min-h-screen">
      <nav className="mx-auto flex w-full max-w-3xl flex-wrap items-center justify-between gap-x-3 gap-y-2 px-4 pt-4">
        <div className="flex min-w-0 items-center gap-2 whitespace-nowrap">
          <Link
            href="/"
            className="text-base font-bold text-potato-600 hover:text-potato-700 transition-colors flex items-center gap-1.5"
          >
            <span>🥔</span>
            <span>Potaeto</span>
          </Link>
          <span className="text-[var(--muted)]">/</span>
          <Link
            href="/journal"
            className="text-sm font-semibold text-[var(--muted)] hover:text-potato-600"
          >
            Journal
          </Link>
          <span className="text-[var(--muted)]">/</span>
          <span className="text-sm font-semibold text-[var(--foreground)]">Entry</span>
        </div>
        <Link href="/journal" className="btn-secondary text-xs px-3 py-1.5">
          ← All entries
        </Link>
      </nav>

      {entryId ? (
        <EntryDetail entryId={entryId} />
      ) : (
        <main className="mx-auto w-full max-w-3xl px-4 py-10">
          <div
            role="alert"
            className="rounded-xl border border-[var(--card-border)] bg-[var(--card)] px-4 py-8 text-center"
          >
            <p className="font-medium text-[var(--foreground)]">No entry selected</p>
            <p className="mt-1 text-sm text-[var(--muted)]">
              This link does not name a journal entry. Open the journal and choose an entry to view
              it here.
            </p>
            <Link href="/journal" className="btn-primary mt-4 inline-flex px-5 py-2.5 text-sm">
              Back to journal
            </Link>
          </div>
        </main>
      )}
    </div>
  );
}

export default function JournalEntryPage() {
  return (
    <Suspense fallback={<EntryFallback />}>
      <JournalEntryContent />
    </Suspense>
  );
}
