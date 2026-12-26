'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { FRONTEND_MODULES } from '@/lib/modules/catalog.generated';

const HOME_NAV = FRONTEND_MODULES
  .filter((module) => module.homeNav)
  .sort((a, b) => a.navOrder - b.navOrder || a.id.localeCompare(b.id));

const HOME_TILES = FRONTEND_MODULES
  .filter((module) => module.homeTile)
  .sort((a, b) => a.tileOrder - b.tileOrder || a.id.localeCompare(b.id));

const HOME_LINKS = [
  { key: 'chat', icon: '💬', label: 'Chat', href: '/chat' as string | null },
  ...HOME_TILES.map((module) => ({
    key: module.id,
    icon: module.icon,
    label: module.tileLabel || module.title,
    href: module.href as string | null,
  })),
  { key: 'monitor', icon: '📈', label: 'Monitor', href: null as string | null },
];

export default function HomePage() {
  const router = useRouter();
  const [isPaired, setIsPaired] = useState<boolean>(false);

  useEffect(() => {
    try {
      const token = localStorage.getItem('potaeto_device_token');
      if (token) {
        setIsPaired(true);
        // Auto-navigate to chat for paired mobile companion experience
        router.replace('/chat');
      }
    } catch {
      // Ignore localStorage restrictions
    }
  }, [router]);

  return (
    <main className="min-h-screen flex flex-col pt-safe pb-safe">
      <nav className="flex items-center justify-between gap-2 px-4 sm:px-6 py-3 max-w-5xl mx-auto w-full">
        <span className="text-lg sm:text-xl font-bold text-potato-600 shrink-0 whitespace-nowrap">
          Potaeto
        </span>
        <div className="flex min-w-0 items-center gap-1 sm:gap-2 overflow-x-auto whitespace-nowrap">
          {HOME_NAV.map((module) => (
            <Link
              key={module.id}
              href={module.href}
              aria-label={module.navLabel || module.title}
              title={module.title}
              className="btn-ghost text-xs sm:text-sm px-2 sm:px-4 py-1.5 sm:py-2 min-h-[44px] sm:min-h-0 text-potato-600 shrink-0 gap-1 sm:gap-2"
            >
              <span aria-hidden="true">{module.icon}</span>
              <span className="hidden sm:inline">{module.navLabel || module.title}</span>
            </Link>
          ))}
          {isPaired ? (
            <Link
              href="/chat"
              className="inline-flex items-center gap-1.5 px-3 py-1.5 min-h-[44px] sm:min-h-0 rounded-full text-xs font-semibold bg-emerald-500/10 text-emerald-600 border border-emerald-500/20 shrink-0"
            >
              <span className="w-1.5 h-1.5 rounded-full bg-emerald-500 animate-pulse" />
              Paired
            </Link>
          ) : (
            <Link
              href="/pair"
              className="btn-ghost text-xs sm:text-sm px-2.5 sm:px-4 py-1.5 sm:py-2 min-h-[44px] sm:min-h-0 text-potato-600 shrink-0"
            >
              Pair device
            </Link>
          )}
        </div>
      </nav>

      <div className="flex-1 flex flex-col items-center justify-center px-6 pb-20">
        <div className="text-center space-y-8 max-w-2xl animate-fade-in">
          <div className="inline-flex items-center gap-2 rounded-full bg-potato-100 dark:bg-potato-900/30 px-4 py-1.5 text-sm font-medium text-potato-700 dark:text-potato-300">
            <span className="w-2 h-2 rounded-full bg-potato-500 animate-pulse" />
            {isPaired ? 'Living Figurine Active' : 'MVP Preview'}
          </div>

          <h1 className="text-5xl sm:text-6xl font-bold tracking-tight text-balance leading-[1.1]">
            One agent.
            <span className="text-potato-500 block">Always on.</span>
          </h1>

          <p className="text-lg text-[var(--muted)] max-w-lg mx-auto text-balance leading-relaxed">
            {isPaired
              ? 'Potaeto is paired and running live on your device. Ready to converse and orchestrate.'
              : 'Potaeto remembers what matters, runs on your own machine, and is reachable from the browser or Telegram. Pair this device to start chatting.'}
          </p>

          <div className="flex flex-col sm:flex-row gap-3 justify-center pt-2">
            {isPaired ? (
              <Link href="/chat" className="btn-primary text-base px-8 py-3">
                Talk to Potaeto 🥔
              </Link>
            ) : (
              <>
                <Link href="/pair" className="btn-primary text-base px-8 py-3">
                  Pair this device
                </Link>
                <Link href="/chat" className="btn-secondary text-base px-8 py-3">
                  Open chat
                </Link>
              </>
            )}
          </div>

          <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 pt-8 max-w-xl mx-auto">
            {HOME_LINKS.map((tile) => {
              const content = (
                <>
                  <span className="text-2xl block mb-1">{tile.icon}</span>
                  <span className="text-xs font-medium text-[var(--muted)]">{tile.label}</span>
                </>
              );
              return tile.href ? (
                <Link
                  key={tile.key}
                  href={tile.href}
                  className="card p-3 text-center transition-all hover:border-potato-300 dark:hover:border-potato-700 hover:shadow-sm"
                >
                  {content}
                </Link>
              ) : (
                <div key={tile.key} className="card p-3 text-center">
                  {content}
                </div>
              );
            })}
          </div>
        </div>
      </div>

      <footer className="text-center py-6 text-xs text-[var(--muted)]">
        Potaeto Release 1 — one persona, one shared conversation
      </footer>
    </main>
  );
}
