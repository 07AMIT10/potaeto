'use client';

import { useCallback, useEffect, useRef, useState, type KeyboardEvent } from 'react';

export type WearablesTabId = 'today' | 'sessions' | 'notes' | 'watch';

const WEARABLES_TABS: Array<{ id: WearablesTabId; label: string }> = [
  { id: 'today', label: 'Today' },
  { id: 'sessions', label: 'Sessions' },
  { id: 'notes', label: 'Notes' },
  { id: 'watch', label: 'Watch' },
];

export interface WearablesTabsProps {
  active: WearablesTabId;
  onSelect: (tab: WearablesTabId) => void;
  notesCount?: number;
  pendingCommandsCount?: number;
}

/** Segmented control with an animated active pill and roving tab focus. */
export function WearablesTabs({
  active,
  onSelect,
  notesCount = 0,
  pendingCommandsCount = 0,
}: WearablesTabsProps) {
  const tabRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const containerRef = useRef<HTMLDivElement>(null);
  const [pill, setPill] = useState({ left: 0, width: 0, ready: false });
  const signature = `${active}:${notesCount}:${pendingCommandsCount}`;

  const updatePill = useCallback(() => {
    const index = WEARABLES_TABS.findIndex((tab) => tab.id === active);
    const tab = tabRefs.current[index];
    if (!tab) return;
    setPill({ left: tab.offsetLeft, width: tab.offsetWidth, ready: true });
  }, [active]);

  useEffect(() => {
    updatePill();
    const container = containerRef.current;
    if (!container) return;
    const observer =
      typeof ResizeObserver === 'function' ? new ResizeObserver(updatePill) : null;
    observer?.observe(container);
    window.addEventListener('resize', updatePill);
    return () => {
      observer?.disconnect();
      window.removeEventListener('resize', updatePill);
    };
  }, [signature, updatePill]);

  function moveFocus(event: KeyboardEvent<HTMLButtonElement>, index: number): void {
    let nextIndex: number;
    switch (event.key) {
      case 'ArrowRight':
        nextIndex = (index + 1) % WEARABLES_TABS.length;
        break;
      case 'ArrowLeft':
        nextIndex = (index - 1 + WEARABLES_TABS.length) % WEARABLES_TABS.length;
        break;
      case 'Home':
        nextIndex = 0;
        break;
      case 'End':
        nextIndex = WEARABLES_TABS.length - 1;
        break;
      default:
        return;
    }
    event.preventDefault();
    onSelect(WEARABLES_TABS[nextIndex].id);
    tabRefs.current[nextIndex]?.focus();
  }

  return (
    <div
      ref={containerRef}
      className="relative sticky top-[env(safe-area-inset-top,0px)] z-30 flex min-w-0 gap-1 overflow-x-auto rounded-2xl border border-[var(--card-border)] bg-[var(--background)]/95 p-1 py-1.5 backdrop-blur-sm"
      role="tablist"
      aria-label="Wearables sections"
    >
      <span
        className={`pointer-events-none absolute bottom-1 left-0 top-1 rounded-xl bg-potato-500 shadow-sm transition-transform duration-200 ease-out motion-reduce:transition-none ${
          pill.ready ? '' : 'invisible'
        }`}
        style={{ width: pill.width, transform: `translate3d(${pill.left}px, 0, 0)` }}
        aria-hidden="true"
      />
      {WEARABLES_TABS.map((tab, index) => {
        const selected = active === tab.id;
        return (
          <button
            key={tab.id}
            ref={(element) => {
              tabRefs.current[index] = element;
            }}
            type="button"
            id={`wearables-tab-${tab.id}`}
            role="tab"
            aria-selected={selected}
            aria-controls="wearables-panel"
            tabIndex={selected ? 0 : -1}
            className={`relative z-10 flex min-h-[44px] min-w-0 flex-1 items-center justify-center whitespace-nowrap rounded-xl border-b-2 px-2 py-2 text-xs font-semibold transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-potato-500 sm:px-4 ${
              selected
                ? 'border-potato-600 text-white'
                : 'border-transparent text-[var(--muted)] hover:text-[var(--foreground)]'
            }`}
            onClick={() => onSelect(tab.id)}
            onKeyDown={(event) => moveFocus(event, index)}
          >
            <span>{tab.label}</span>
            {tab.id === 'notes' && notesCount > 0 && (
              <span
                className={`ml-1 inline-flex min-w-[1.1rem] items-center justify-center rounded-full px-1 text-[10px] tabular-nums ${
                  selected ? 'bg-white/20 text-white' : 'bg-black/5 text-[var(--muted)] dark:bg-white/10'
                }`}
              >
                {notesCount}
              </span>
            )}
            {tab.id === 'watch' && pendingCommandsCount > 0 && (
              <>
                <span
                  className="ml-1.5 h-1.5 w-1.5 shrink-0 rounded-full bg-amber-400 ring-2 ring-amber-400/20"
                  aria-hidden="true"
                />
                <span className="sr-only"> pending commands</span>
              </>
            )}
          </button>
        );
      })}
    </div>
  );
}
