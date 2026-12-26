'use client';

import Link from 'next/link';
import type { MovementCard } from '@/modules/movement/lib/types';

export interface MovementRouteCardProps {
  card: MovementCard;
  /** Smaller layout for the voice view under LiveCaptions. */
  compact?: boolean;
}

/**
 * Small chat reference to one archived activity. The payload carries only ids
 * and display strings — never coordinates — and the whole card links to the
 * in-app session page, so it stays inside the Tauri shell.
 */
export function MovementRouteCard({ card, compact = false }: MovementRouteCardProps) {
  return (
    <article
      data-testid={compact ? 'movement-route-card-compact' : 'movement-route-card'}
      className={`card min-w-0 ${
        compact ? 'p-2.5' : 'p-3.5'
      } transition-opacity hover:opacity-80`}
    >
      <Link
        href={card.href}
        className="flex min-h-11 items-center justify-between gap-3"
      >
        <div className="min-w-0">
          <p className="text-[10px] font-semibold uppercase tracking-wide text-potato-600">
            Route
          </p>
          <h3
            className={`truncate font-semibold text-[var(--foreground)] ${
              compact ? 'text-xs' : 'text-sm'
            }`}
          >
            {card.title}
          </h3>
          <p className={`truncate text-[var(--muted)] ${compact ? 'text-[11px]' : 'text-xs'}`}>
            {card.subtitle}
          </p>
        </div>
        <span className="shrink-0 text-xs font-semibold text-potato-600">
          View route <span aria-hidden>›</span>
        </span>
      </Link>
    </article>
  );
}
