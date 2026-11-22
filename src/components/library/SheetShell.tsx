'use client';

import { useEffect, useRef, type ReactNode } from 'react';

export interface SheetShellProps {
  open: boolean;
  title: string;
  onClose: () => void;
  children: ReactNode;
}

/**
 * Accessible bottom-sheet container shared by the speed and sleep menus.
 * Rendered inline (not portalled) so it inherits theme variables; the backdrop
 * is a real button, and Escape closes from anywhere in the sheet.
 */
export function SheetShell({ open, title, onClose, children }: SheetShellProps) {
  const closeRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    if (!open) return;
    closeRef.current?.focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose();
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [open, onClose]);

  if (!open) return null;

  return (
    <div className="fixed inset-0 z-[60] flex items-end justify-center sm:items-center">
      <button
        type="button"
        aria-label={`Close ${title}`}
        onClick={onClose}
        className="absolute inset-0 bg-black/50 backdrop-blur-[2px]"
      />
      <div
        role="dialog"
        aria-modal="true"
        aria-label={title}
        className="relative max-h-[85dvh] w-full overflow-y-auto rounded-t-3xl border border-[var(--card-border)] bg-[var(--card)] shadow-2xl animate-slide-up sm:max-w-md sm:rounded-3xl pt-safe pb-safe"
      >
        <header className="flex items-center justify-between gap-3 px-4 pb-2 pt-1">
          <h2 className="text-base font-semibold">{title}</h2>
          <button
            ref={closeRef}
            type="button"
            onClick={onClose}
            aria-label="Close"
            className="flex h-11 w-11 items-center justify-center rounded-full text-[var(--muted)] transition-colors hover:bg-black/5 dark:hover:bg-white/10"
          >
            <svg aria-hidden="true" viewBox="0 0 24 24" className="h-5 w-5" fill="none" stroke="currentColor" strokeWidth="2">
              <path d="M6 6l12 12M18 6L6 18" strokeLinecap="round" />
            </svg>
          </button>
        </header>
        <div className="px-4 pb-5">{children}</div>
      </div>
    </div>
  );
}
