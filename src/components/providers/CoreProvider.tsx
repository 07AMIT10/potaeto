'use client';

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from 'react';
import { CoreClient, CoreError } from '@/lib/core/client';
import {
  DEFAULT_REMOTE_CORE_URL,
  isTauriEnvironment,
  resolveCoreBaseUrl,
} from '@/lib/core/config';
import { LocalDb } from '@/lib/core/db';
import { SyncEngine } from '@/lib/core/sync';
import type { ConversationInfo, PrimaryAgent } from '@/lib/core/types';

export { DEFAULT_REMOTE_CORE_URL, isTauriEnvironment, resolveCoreBaseUrl };

/**
 * Resolve the core base URL baked into the client bundle or persisted in localStorage.
 *
 * Production builds leave `NEXT_PUBLIC_CORE_URL` empty so requests go to
 * relative `/v1/*` paths and Caddy proxies them same-origin. Tauri mobile
 * companion defaults to untethered remote tunnel or custom URL configured by user.
 */
export function coreBaseUrl(value?: string): string {
  return resolveCoreBaseUrl(value);
}

export interface CoreContextValue {
  client: CoreClient;
  db: LocalDb;
  sync: SyncEngine;
  /** The shared (user, primary agent) conversation, once resolved. */
  conversationId: string | null;
  agent: PrimaryAgent | null;
  online: boolean;
  /** True once the first boot attempt has completed (success or failure). */
  booted: boolean;
  /** Incremented after a successful flush+pull so consumers can reload. */
  syncVersion: number;
  /** (Re)resolve the agent/conversation and reconcile with the core. */
  boot: () => Promise<void>;
  /** The currently active core server URL. */
  serverUrl: string;
  /** Change server URL, persist to localStorage, and reconnect. */
  setServerUrl: (url: string) => Promise<void>;
}

const CoreContext = createContext<CoreContextValue | null>(null);

export function CoreProvider({ children }: { children: ReactNode }) {
  const [serverUrl, setServerUrlState] = useState<string>(() => coreBaseUrl());

  const { client, db, sync } = useMemo(() => {
    const client = new CoreClient({ baseUrl: serverUrl });
    const db = new LocalDb('potaeto');
    const sync = new SyncEngine(db, client);
    return { client, db, sync };
  }, [serverUrl]);

  const [conversationId, setConversationId] = useState<string | null>(null);
  const [agent, setAgent] = useState<PrimaryAgent | null>(null);
  const [online, setOnline] = useState<boolean>(
    () => typeof navigator === 'undefined' || navigator.onLine,
  );
  const [booted, setBooted] = useState(false);
  const [syncVersion, setSyncVersion] = useState(0);

  const boot = useCallback(async () => {
    try {
      const [agent, conversation] = await Promise.all([
        client.getPrimaryAgent(),
        client.getConversation(),
      ]);
      setAgent(agent);
      setConversationId(conversation.id);
      // Persist before reconciling so an offline reload can still render the
      // cached conversation even if flush/pull below fails.
      await db.saveAgent(agent);
      await db.saveConversationId(conversation.id);
      // The shell only needs the agent + conversation. Render it now; the
      // flush/pull reconciliation can take two more WAN round trips and must
      // not hold the chat behind a spinner.
      setBooted(true);
      await sync.flush();
      await sync.pull();
      setSyncVersion((v) => v + 1);
    } catch (error) {
      // A 401/403 means this device is not paired: do not resurrect a stale
      // cache. Any other failure (offline, core unreachable) hydrates the
      // cached agent + conversation so offline reloads keep their history and
      // can queue messages for the next flush.
      if (!(error instanceof CoreError && (error.status === 401 || error.status === 403))) {
        const [cachedAgent, cachedConversationId] = await Promise.all([
          db.getAgent(),
          db.getConversationId(),
        ]);
        if (cachedAgent) setAgent(cachedAgent);
        if (cachedConversationId) setConversationId(cachedConversationId);
      }
    } finally {
      setBooted(true);
    }
  }, [client, db, sync]);

  const setServerUrl = useCallback(async (newUrl: string) => {
    const trimmed = newUrl.trim().replace(/\/+$/, '');
    if (typeof window !== 'undefined') {
      try {
        if (trimmed) {
          localStorage.setItem('potaeto_core_url', trimmed);
        } else {
          localStorage.removeItem('potaeto_core_url');
        }
      } catch {
        // Storage access restricted
      }
    }
    const resolved = coreBaseUrl();
    client.setBaseUrl?.(resolved);
    setServerUrlState(resolved);
  }, [client]);

  useEffect(() => {
    void boot();
    const onOnline = () => {
      setOnline(true);
      void boot();
    };
    const onOffline = () => setOnline(false);
    window.addEventListener('online', onOnline);
    window.addEventListener('offline', onOffline);
    return () => {
      window.removeEventListener('online', onOnline);
      window.removeEventListener('offline', onOffline);
    };
  }, [boot]);

  const value = useMemo<CoreContextValue>(
    () => ({
      client,
      db,
      sync,
      conversationId,
      agent,
      online,
      booted,
      syncVersion,
      boot,
      serverUrl,
      setServerUrl,
    }),
    [
      client,
      db,
      sync,
      conversationId,
      agent,
      online,
      booted,
      syncVersion,
      boot,
      serverUrl,
      setServerUrl,
    ],
  );

  return <CoreContext.Provider value={value}>{children}</CoreContext.Provider>;
}

export function useCoreContext(): CoreContextValue | null {
  return useContext(CoreContext);
}

const DEFAULT_FALLBACK_CORE: CoreContextValue = {
  client: new CoreClient({ baseUrl: coreBaseUrl() }),
  db: new LocalDb('potaeto'),
  sync: null as unknown as SyncEngine,
  conversationId: null,
  agent: null,
  online: typeof navigator === 'undefined' || navigator.onLine,
  booted: true,
  syncVersion: 0,
  boot: async () => {},
  serverUrl: coreBaseUrl(),
  setServerUrl: async (newUrl: string) => {
    if (typeof window !== 'undefined') {
      try {
        const trimmed = newUrl.trim().replace(/\/+$/, '');
        if (trimmed) {
          localStorage.setItem('potaeto_core_url', trimmed);
        } else {
          localStorage.removeItem('potaeto_core_url');
        }
      } catch {
        // Storage access restricted
      }
    }
  },
};

export function useCore(): CoreContextValue {
  const ctx = useContext(CoreContext);
  return ctx ?? DEFAULT_FALLBACK_CORE;
}
