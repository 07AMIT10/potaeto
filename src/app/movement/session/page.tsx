'use client';

import { Suspense, useMemo } from 'react';
import Link from 'next/link';
import { useSearchParams } from 'next/navigation';
import { CoreProvider, useCore } from '@/components/providers/CoreProvider';
import { movementCsp } from '@/modules/movement/components/MovementMap';
import { SessionDetail } from '@/modules/movement/components/SessionDetail';

function SessionFallback() {
  return (
    <main className="min-h-screen flex flex-col items-center justify-center px-6">
      <div className="flex gap-1.5">
        <span className="typing-dot" />
        <span className="typing-dot" style={{ animationDelay: '150ms' }} />
        <span className="typing-dot" style={{ animationDelay: '300ms' }} />
      </div>
      <span className="sr-only">Loading this walk…</span>
    </main>
  );
}

function SessionPageContent() {
  const searchParams = useSearchParams();
  const sessionId = searchParams?.get('id') ?? '';
  const { booted, online, agent, serverUrl } = useCore();
  // The core origin (Tauri/Android) must be reachable from this document, which
  // is served from the Tauri origin, not the core's. Derived from the resolved
  // client base URL, never hardcoded; same-origin deployments add nothing.
  const csp = useMemo(() => movementCsp(serverUrl), [serverUrl]);

  if (!booted) return <SessionFallback />;

  if (!agent) {
    return (
      <main className="min-h-screen flex flex-col items-center justify-center px-6 text-center">
        <span className="text-5xl mb-4" aria-hidden>
          🚶
        </span>
        <h1 className="text-2xl font-bold text-potato-600">
          {online ? 'Device not paired' : "You're offline"}
        </h1>
        <p className="mt-2 max-w-sm text-[var(--muted)]">
          {online
            ? 'Pair this device to open this walk and its route.'
            : 'Reconnect to open this walk.'}
        </p>
        <div className="mt-6 flex flex-col items-center gap-3">
          <Link href="/pair" className="btn-primary px-6 py-3">
            Pair this device
          </Link>
          <Link href="/movement" className="btn-secondary px-6 py-3">
            Back to Movement
          </Link>
        </div>
      </main>
    );
  }

  return (
    <main className="min-h-screen flex flex-col max-w-5xl mx-auto w-full px-3 sm:px-6 py-4 sm:py-6 pt-safe pb-safe">
      <meta httpEquiv="Content-Security-Policy" content={csp} />
      <nav className="flex items-center justify-between gap-3 pb-4 sm:pb-6 border-b border-[var(--card-border)] mb-4 sm:mb-6">
        <div className="flex min-w-0 items-center gap-2">
          <Link
            href="/"
            className="text-xl font-bold text-potato-600 hover:opacity-80 transition-opacity"
          >
            Potaeto
          </Link>
          <span className="text-[var(--muted)]">/</span>
          <Link
            href="/movement"
            className="text-sm font-semibold text-[var(--muted)] hover:text-potato-600"
          >
            Movement
          </Link>
          <span className="text-[var(--muted)]">/</span>
          <span className="truncate text-sm font-semibold text-[var(--foreground)]">
            Walk
          </span>
        </div>
        <Link href="/movement" className="btn-secondary text-xs px-3 py-1.5">
          ← All walks
        </Link>
      </nav>

      <SessionDetail sessionId={sessionId} />

      <footer className="mt-12 text-center py-6 text-xs text-[var(--muted)] border-t border-[var(--card-border)]">
        Potaeto Movement &middot; Route data stays on your own machine
      </footer>
    </main>
  );
}

export default function MovementSessionPage() {
  return (
    <CoreProvider>
      <Suspense fallback={<SessionFallback />}>
        <SessionPageContent />
      </Suspense>
    </CoreProvider>
  );
}
