'use client';

import Link from 'next/link';
import { CoreProvider, useCore } from '@/components/providers/CoreProvider';
import { NotesShell } from '@/modules/notes/components/NotesShell';

function NotesPageContent() {
  const { booted, online, agent } = useCore();

  if (!booted) {
    return (
      <main className="min-h-screen flex flex-col items-center justify-center px-6">
        <div className="flex gap-1.5">
          <span className="typing-dot" />
          <span className="typing-dot" style={{ animationDelay: '150ms' }} />
          <span className="typing-dot" style={{ animationDelay: '300ms' }} />
        </div>
        <span className="sr-only">Connecting to your notes…</span>
      </main>
    );
  }

  if (!agent) {
    return (
      <main className="min-h-screen flex flex-col items-center justify-center px-6 text-center">
        <span className="text-5xl mb-4" aria-hidden>
          📝
        </span>
        <h1 className="text-2xl font-bold text-potato-600">
          {online ? 'Device not paired' : "You're offline"}
        </h1>
        <p className="mt-2 max-w-sm text-[var(--muted)]">
          {online
            ? 'Pair this device with Potaeto to capture and review your notes.'
            : 'Reconnect to load your drafts and confirmed notes.'}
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
          <Link
            href="/"
            className="text-xl font-bold text-potato-600 hover:opacity-80 transition-opacity"
          >
            Potaeto
          </Link>
          <span className="text-[var(--muted)]">/</span>
          <span className="text-sm font-semibold text-[var(--foreground)]">Notes</span>
        </div>
        <Link href="/chat" className="btn-secondary text-xs px-3 py-1.5">
          💬 Open Chat
        </Link>
      </nav>

      <NotesShell />

      <footer className="mt-12 text-center py-6 text-xs text-[var(--muted)] border-t border-[var(--card-border)]">
        Potaeto Notes &middot; Verbatim capture, drafts until you confirm
      </footer>
    </main>
  );
}

export default function NotesPage() {
  return (
    <CoreProvider>
      <NotesPageContent />
    </CoreProvider>
  );
}
