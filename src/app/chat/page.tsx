'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import { CoreProvider, useCore } from '@/components/providers/CoreProvider';
import { PlayerProvider } from '@/modules/library/components/PlayerProvider';
import { LibraryApi } from '@/modules/library/lib/api';
import { ChatUI } from '@/app/(app)/chat/[entityId]/ChatUI';
import { ServerConnectionModal } from '@/components/chat/ServerConnectionModal';

type StorageStatus = 'checking' | 'granted' | 'denied' | 'unsupported';

/**
 * Ask the browser to keep IndexedDB out of eviction and surface the answer.
 * A denied request is not fatal — sync/backup is still the source of truth —
 * but the user should know the offline cache is best-effort.
 */
function usePersistentStorage(): StorageStatus {
  const [status, setStatus] = useState<StorageStatus>(() =>
    typeof navigator === 'undefined' || !navigator.storage?.persist
      ? 'unsupported'
      : 'checking',
  );
  useEffect(() => {
    if (typeof navigator === 'undefined' || !navigator.storage?.persist) return;
    let cancelled = false;
    (async () => {
      try {
        const already = await navigator.storage.persisted();
        const granted = already || (await navigator.storage.persist());
        if (!cancelled) setStatus(granted ? 'granted' : 'denied');
      } catch {
        if (!cancelled) setStatus('denied');
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);
  return status;
}

function StorageStatusBadge({ status }: { status: StorageStatus }) {
  if (status === 'checking' || status === 'unsupported' || status === 'granted') return null;
  return (
    <div className="mb-2 text-xs text-amber-600 dark:text-amber-400/90 text-center px-3 py-1 bg-amber-500/10 border border-amber-500/20 rounded-md" data-testid="storage-status">
      Offline storage: best-effort (browser may evict cache when storage is low).{' '}
      <Link href="/pair" className="underline underline-offset-2 hover:text-amber-700 dark:hover:text-amber-300">
        Settings
      </Link>
    </div>
  );
}

function ChatPageContent() {
  const { agent, conversationId, online, booted } = useCore();
  const storageStatus = usePersistentStorage();
  const [isServerSettingsOpen, setIsServerSettingsOpen] = useState(false);

  if (!booted) {
    return (
      <main className="min-h-screen flex flex-col items-center justify-center px-6">
        <div className="flex gap-1.5">
          <span className="typing-dot" />
          <span className="typing-dot" style={{ animationDelay: '150ms' }} />
          <span className="typing-dot" style={{ animationDelay: '300ms' }} />
        </div>
      </main>
    );
  }

  if (!agent || !conversationId) {
    return (
      <main className="min-h-screen flex flex-col items-center justify-center px-6 text-center">
        <span className="text-5xl mb-4" aria-hidden>
          🥔
        </span>
        <h1 className="text-2xl font-bold text-potato-600">
          {online ? 'Device not paired' : "You're offline"}
        </h1>
        <p className="mt-2 max-w-sm text-[var(--muted)]">
          {online
            ? 'Pair this device with Potaeto to start chatting.'
            : 'Reconnect to load your conversation with Potaeto.'}
        </p>
        <div className="mt-6 flex flex-col items-center gap-3">
          <Link href="/pair" className="btn-primary px-6 py-3">
            Pair this device
          </Link>
          <button
            type="button"
            onClick={() => setIsServerSettingsOpen(true)}
            className="btn-ghost text-xs text-[var(--muted)] hover:text-potato-600 flex items-center gap-1.5 py-1.5 px-3 rounded-lg border border-[var(--card-border)]"
            data-testid="configure-server-btn"
          >
            🌐 Configure Server Connection
          </button>
          <Link href="/" className="btn-secondary px-6 py-3">
            Back home
          </Link>
        </div>
        <div className="mt-6">
          <StorageStatusBadge status={storageStatus} />
        </div>
        <ServerConnectionModal
          isOpen={isServerSettingsOpen}
          onClose={() => setIsServerSettingsOpen(false)}
        />
      </main>
    );
  }

  return (
    <main className="h-[100dvh] max-h-[100dvh] flex flex-col w-full overflow-hidden">
      {!online && (
        <div className="rounded-lg bg-amber-100 dark:bg-amber-900/30 text-amber-800 dark:text-amber-200 px-4 py-1.5 text-xs text-center shrink-0">
          You&apos;re offline — messages will sync when you reconnect.
        </div>
      )}
      <ChatUI entityId={agent.id} entityName={agent.name} avatarTemplate="potato" />
    </main>
  );
}

/**
 * Keep a player bridge alive on the chat screen so "play my book" works from
 * `Ask Po`, not only from `/library`. Players are not rendered here, so the
 * library layout remains the only surface with a mini player/sheet.
 */
function ChatPlayerShell() {
  const { client, agent, online } = useCore();
  const api = useMemo(() => new LibraryApi(client), [client]);
  const resolveChapterUrl = useCallback(
    (assetId: string) => api.getTicket(assetId, 'm4b').then((ticket) => ticket.url),
    [api],
  );

  return (
    <PlayerProvider
      progressClient={client}
      playerClient={agent && online ? client : undefined}
      resolveChapterUrl={resolveChapterUrl}
      renderPlayers={false}
    >
      <ChatPageContent />
    </PlayerProvider>
  );
}

export default function ChatPage() {
  return (
    <CoreProvider>
      <ChatPlayerShell />
    </CoreProvider>
  );
}
