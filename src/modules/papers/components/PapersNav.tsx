'use client';

import Link from 'next/link';

export interface PapersNavProps {
  /** Current page label shown after the Papers breadcrumb. */
  current?: string;
  /** Show a "← All papers" link on the right (detail view). */
  showBack?: boolean;
}

/** Shared breadcrumb/header for the Papers routes, matching Journal/Polestar. */
export function PapersNav({ current, showBack = false }: PapersNavProps) {
  return (
    <nav className="mb-4 flex flex-wrap items-center justify-between gap-x-3 gap-y-2 border-b border-[var(--card-border)] pb-3 sm:mb-6 sm:pb-4">
      <div className="flex min-w-0 items-center gap-2 whitespace-nowrap">
        <Link
          href="/"
          className="flex items-center gap-1.5 text-base font-bold text-potato-600 transition-colors hover:text-potato-700"
        >
          <span aria-hidden="true">🥔</span>
          <span>Potaeto</span>
        </Link>
        <span className="text-[var(--muted)]" aria-hidden="true">
          /
        </span>
        <Link
          href="/papers"
          className={
            current
              ? 'text-sm font-semibold text-[var(--muted)] hover:text-potato-600'
              : 'text-base font-semibold text-[var(--foreground)]'
          }
        >
          Papers
        </Link>
        {current ? (
          <>
            <span className="text-[var(--muted)]" aria-hidden="true">
              /
            </span>
            <span className="max-w-[10rem] truncate text-sm font-semibold text-[var(--foreground)] sm:max-w-xs">
              {current}
            </span>
          </>
        ) : null}
      </div>
      <div className="flex items-center gap-2">
        {showBack ? (
          <Link href="/papers" className="btn-secondary px-3 py-1.5 text-xs">
            ← All papers
          </Link>
        ) : null}
        <Link href="/journal" className="btn-ghost px-2.5 py-1.5 text-xs">
          <span aria-hidden="true">📓</span> Journal
        </Link>
        <Link href="/chat" className="btn-ghost px-2.5 py-1.5 text-xs">
          <span aria-hidden="true">💬</span> Chat
        </Link>
      </div>
    </nav>
  );
}
