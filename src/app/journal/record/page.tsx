'use client';

import Link from 'next/link';
import { RecordScreen } from '@/modules/journal/components/RecordScreen';

export default function JournalRecordPage() {
  return (
    <div className="min-h-screen">
      <nav className="mx-auto flex w-full max-w-xl flex-wrap items-center justify-between gap-x-3 gap-y-2 px-4 pt-4">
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
          <span className="text-sm font-semibold text-[var(--foreground)]">Record</span>
        </div>
      </nav>
      <RecordScreen />
    </div>
  );
}
