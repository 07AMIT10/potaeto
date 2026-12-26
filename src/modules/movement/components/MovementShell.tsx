'use client';

/**
 * Movement shell: one static page hosting Now, Plan, and History as tabs.
 *
 * The shell owns only navigation chrome and the two small badges (a live
 * recording dot and the saved-route count). All session/route data belongs to
 * the mounted view, so switching tabs never double-fetches the archive.
 */

import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent,
} from 'react';
import { useCore } from '@/components/providers/CoreProvider';
import { MovementApi } from '@/modules/movement/lib/api';
import {
  loadMovementBridge,
  type PluginListenerHandle,
} from '@/modules/movement/native/movement';
import { HistoryView } from './HistoryView';
import { NowView } from './NowView';
import { PlanView } from './PlanView';

type MovementTab = 'now' | 'plan' | 'history';

interface Tab {
  id: MovementTab;
  label: string;
}

const TABS: Tab[] = [
  { id: 'now', label: 'Now' },
  { id: 'plan', label: 'Plan' },
  { id: 'history', label: 'History' },
];

/** Unknown, empty, or stale hashes always land on the archive. */
function tabFromHash(hash: string): MovementTab {
  const id = hash.replace(/^#/, '');
  return TABS.some((tab) => tab.id === id) ? (id as MovementTab) : 'history';
}

interface MovementTabsProps {
  active: MovementTab;
  recording: boolean;
  routeCount: number | null;
  onSelect: (tab: MovementTab) => void;
}

/** Segmented control with an animated active pill and roving tab focus. */
function MovementTabs({ active, recording, routeCount, onSelect }: MovementTabsProps) {
  const tabRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const containerRef = useRef<HTMLDivElement>(null);
  const [pill, setPill] = useState({ left: 0, width: 0, ready: false });
  const signature = `${active}:${recording}:${routeCount ?? '-'}`;

  const updatePill = useCallback(() => {
    const index = TABS.findIndex((tab) => tab.id === active);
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
        nextIndex = (index + 1) % TABS.length;
        break;
      case 'ArrowLeft':
        nextIndex = (index - 1 + TABS.length) % TABS.length;
        break;
      case 'Home':
        nextIndex = 0;
        break;
      case 'End':
        nextIndex = TABS.length - 1;
        break;
      default:
        return;
    }
    event.preventDefault();
    onSelect(TABS[nextIndex].id);
    tabRefs.current[nextIndex]?.focus();
  }

  return (
    <div
      ref={containerRef}
      className="relative flex min-w-0 gap-1 overflow-x-auto rounded-2xl border border-[var(--card-border)] bg-[var(--card)] p-1"
      role="tablist"
      aria-label="Movement sections"
    >
      <span
        className={`pointer-events-none absolute bottom-1 top-1 left-0 rounded-xl bg-potato-500 shadow-sm transition-transform duration-200 ease-out motion-reduce:transition-none ${
          pill.ready ? '' : 'invisible'
        }`}
        style={{ width: pill.width, transform: `translate3d(${pill.left}px, 0, 0)` }}
        aria-hidden="true"
      />
      {TABS.map((tab, index) => {
        const selected = active === tab.id;
        return (
          <button
            key={tab.id}
            ref={(element) => {
              tabRefs.current[index] = element;
            }}
            type="button"
            id={`movement-tab-${tab.id}`}
            role="tab"
            aria-selected={selected}
            aria-controls={`movement-panel-${tab.id}`}
            tabIndex={selected ? 0 : -1}
            className={`relative z-10 flex min-h-11 flex-1 items-center justify-center whitespace-nowrap rounded-xl px-4 py-2 text-xs font-semibold transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-potato-500 ${
              selected ? 'text-white' : 'text-[var(--muted)] hover:text-[var(--foreground)]'
            }`}
            onClick={() => onSelect(tab.id)}
            onKeyDown={(event) => moveFocus(event, index)}
          >
            {tab.label}
            {tab.id === 'now' && recording && (
              <>
                <span
                  className="ml-1.5 h-1.5 w-1.5 rounded-full bg-amber-400 ring-2 ring-amber-400/20"
                  aria-hidden="true"
                />
                <span className="sr-only">recording</span>
              </>
            )}
            {tab.id === 'plan' && routeCount !== null && (
              <span
                className={`ml-1.5 text-[11px] tabular-nums ${
                  selected ? 'text-white/85' : 'text-[var(--muted)]'
                }`}
              >
                {routeCount}
              </span>
            )}
          </button>
        );
      })}
    </div>
  );
}

/**
 * The movement page shell. Only the selected view is mounted, so its data
 * fetching (and its nested filter tablist) never competes with the other tabs.
 */
export function MovementShell() {
  const { client } = useCore();
  const api = useMemo(() => new MovementApi(client), [client]);
  // The page only mounts the shell after boot (client-side), so reading the
  // hash in the initializer cannot disagree with prerendered markup. Invalid
  // hashes fall back to the archive.
  const [active, setActive] = useState<MovementTab>(() =>
    typeof window === 'undefined' ? 'history' : tabFromHash(window.location.hash),
  );
  const [routeCount, setRouteCount] = useState<number | null>(null);
  const [recording, setRecording] = useState(false);

  useEffect(() => {
    const onHashChange = () => setActive(tabFromHash(window.location.hash));
    window.addEventListener('hashchange', onHashChange);
    return () => window.removeEventListener('hashchange', onHashChange);
  }, []);

  const selectTab = useCallback((tab: MovementTab) => {
    setActive(tab);
    // replaceState keeps Back/Forward history intact and does not scroll.
    window.history.replaceState(null, '', `#${tab}`);
  }, []);

  // Badge only: the Plan view loads its own routes. Its callback refreshes this
  // count after saves, renames, and deletes.
  useEffect(() => {
    let cancelled = false;
    void api
      .listRoutes()
      .then((routes) => {
        if (!cancelled) setRouteCount(routes.length);
      })
      .catch(() => {
        // No badge when the core cannot answer; the Plan view shows its error.
      });
    return () => {
      cancelled = true;
    };
  }, [api]);

  const handleRoutesChange = useCallback((count: number) => setRouteCount(count), []);

  // Badge only: no recording controls here, and no UI is shown on failure.
  useEffect(() => {
    let cancelled = false;
    let handle: PluginListenerHandle | null = null;
    void loadMovementBridge()
      .then((bridge) => {
        if (cancelled) return;
        void bridge
          .getState()
          .then((snapshot) => {
            if (!cancelled) setRecording(snapshot.recording === true);
          })
          .catch(() => {
            // The state event below fills this in when get_state is unavailable.
          });
        void bridge
          .onState((snapshot) => {
            if (!cancelled) setRecording(snapshot.recording === true);
          })
          .then((listener) => {
            if (cancelled) void listener.unregister();
            else handle = listener;
          })
          .catch(() => {
            // Event subscription is optional; the initial snapshot is enough.
          });
      })
      .catch(() => {
        // Browser and desktop have no native recorder: no dot.
      });
    return () => {
      cancelled = true;
      if (handle) void handle.unregister();
    };
  }, []);

  return (
    <section className="flex min-w-0 flex-col gap-5" aria-label="Movement">
      <MovementTabs
        active={active}
        recording={recording}
        routeCount={routeCount}
        onSelect={selectTab}
      />

      <div
        key={active}
        id={`movement-panel-${active}`}
        role="tabpanel"
        aria-labelledby={`movement-tab-${active}`}
        tabIndex={0}
        className="min-w-0 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-4 focus-visible:outline-potato-500"
      >
        {active === 'now' && <NowView />}
        {active === 'plan' && <PlanView onRoutesChange={handleRoutesChange} />}
        {active === 'history' && <HistoryView />}
      </div>
    </section>
  );
}
