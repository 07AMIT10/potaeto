'use client';

import Link from 'next/link';
import { WearablesShell } from '@/modules/wearables/components/WearablesShell';

// No CoreProvider here: the wearables route only needs the persisted server
// URL and device token (see useServerBaseUrl / the wearables API client),
// so it must not boot Dexie/SyncEngine or resolve a conversation.
export default function WearablesPage() {
  return (
    <main className="min-h-screen flex flex-col max-w-5xl mx-auto w-full px-3 sm:px-6 pt-[max(env(safe-area-inset-top,0px),1rem)] sm:pt-[max(env(safe-area-inset-top,0px),2rem)] pb-[max(env(safe-area-inset-bottom,0px),1rem)] sm:pb-[max(env(safe-area-inset-bottom,0px),2rem)]">
        <nav className="flex flex-wrap items-center justify-between gap-x-3 gap-y-2 pb-3 mb-3 border-b border-[var(--card-border)]">
          <div className="flex min-w-0 items-center gap-2 whitespace-nowrap">
            <Link
              href="/"
              className="text-base font-bold text-potato-600 hover:text-potato-700 transition-colors flex items-center gap-1.5"
            >
              <span>🥔</span>
              <span>Potaeto</span>
            </Link>
            <span className="text-[var(--muted)]">/</span>
            <h1 className="text-base font-semibold text-[var(--foreground)]">Wearables</h1>
          </div>

          <div className="flex min-w-0 items-center gap-1 overflow-x-auto whitespace-nowrap">
            <Link href="/movement" className="btn-ghost text-xs px-2.5 py-1.5 shrink-0">
              Movement
            </Link>
            <Link href="/notes" className="btn-ghost text-xs px-2.5 py-1.5 shrink-0">
              Notes
            </Link>
            <Link href="/journal" className="btn-ghost text-xs px-2.5 py-1.5 shrink-0">
              Journal
            </Link>
            <Link href="/hardware" className="btn-ghost text-xs px-2.5 py-1.5 shrink-0">
              Hardware
            </Link>
            <Link href="/chat" className="btn-secondary text-xs px-3 py-1.5 shrink-0">
              💬 Chat
            </Link>
          </div>
        </nav>

        <div className="flex-1">
          <WearablesShell />
        </div>
    </main>
  );
}
