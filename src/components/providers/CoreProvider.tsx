'use client';

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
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

const DEVICE_TOKEN_STORAGE_KEY = 'potaeto_device_token';
const DEVICE_TOKENS_STORAGE_KEY = 'potaeto_device_tokens';
const CORE_URL_STORAGE_KEY = 'potaeto_core_url';

/**
 * Stable key for a server's device token.
 *
 * Auth cookies are scoped to the server that issued them, so a bearer token
 * must never leak across servers. Trimming and dropping trailing slashes keeps
 * `https://core.example/` and `https://core.example` on the same key; the
 * empty string is the stable key for same-origin (relative `/v1/*`) requests.
 */
export function normalizeServerUrl(url: string): string {
  return url.trim().replace(/\/+$/, '');
}

function readDeviceTokenMap(): Record<string, string> {
  if (typeof window === 'undefined') return {};
  try {
    const raw = localStorage.getItem(DEVICE_TOKENS_STORAGE_KEY);
    if (!raw) return {};
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {};
    const tokens: Record<string, string> = {};
    for (const [url, token] of Object.entries(parsed)) {
      if (typeof token === 'string' && token) {
        tokens[normalizeServerUrl(url)] = token;
      }
    }
    return tokens;
  } catch {
    return {};
  }
}

function writeDeviceTokenMap(tokens: Record<string, string>): void {
  if (typeof window === 'undefined') return;
  try {
    localStorage.setItem(DEVICE_TOKENS_STORAGE_KEY, JSON.stringify(tokens));
  } catch {
    // Storage access restricted
  }
}

/** The token paired with a specific server, or null if this device never was. */
export function getDeviceTokenForServer(serverUrl: string): string | null {
  return readDeviceTokenMap()[normalizeServerUrl(serverUrl)] ?? null;
}

/** Remember a token for one server without touching any other server's token. */
export function storeDeviceTokenForServer(serverUrl: string, token: string): void {
  if (!token) return;
  const tokens = readDeviceTokenMap();
  tokens[normalizeServerUrl(serverUrl)] = token;
  writeDeviceTokenMap(tokens);
}

/**
 * Persist a freshly paired token globally (CoreClient reads it per request)
 * and under the server that issued it, so switching servers can swap it.
 */
export function rememberPairedDeviceToken(serverUrl: string, token: string): void {
  if (typeof window !== 'undefined') {
    try {
      localStorage.setItem(DEVICE_TOKEN_STORAGE_KEY, token);
    } catch {
      // Storage access restricted
    }
  }
  storeDeviceTokenForServer(serverUrl, token);
}

function applyServerSelection(newUrl: string, currentServerUrl: string): void {
  const nextUrl = normalizeServerUrl(newUrl);
  if (typeof window === 'undefined') return;
  try {
    const tokens = readDeviceTokenMap();
    const currentToken = localStorage.getItem(DEVICE_TOKEN_STORAGE_KEY);
    if (currentToken) {
      tokens[normalizeServerUrl(currentServerUrl)] = currentToken;
    }

    // Swap the global token before persisting the new URL: CoreClient attaches
    // whichever token is global at request time, so the target server must
    // only ever see the token it issued (or none at all).
    const nextToken = tokens[nextUrl];
    if (nextToken) {
      localStorage.setItem(DEVICE_TOKEN_STORAGE_KEY, nextToken);
    } else {
      localStorage.removeItem(DEVICE_TOKEN_STORAGE_KEY);
    }

    writeDeviceTokenMap(tokens);
    if (nextUrl) {
      localStorage.setItem(CORE_URL_STORAGE_KEY, nextUrl);
    } else {
      localStorage.removeItem(CORE_URL_STORAGE_KEY);
    }
  } catch {
    // Storage access restricted
  }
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
  // Set once mounted and cleared on unmount so an in-flight boot cannot update
  // state (or trigger React scheduling) after the provider is torn down.
  const aliveRef = useRef(false);

  const boot = useCallback(async () => {
    try {
      const [agent, conversation] = await Promise.all([
        client.getPrimaryAgent(),
        client.getConversation(),
      ]);
      if (!aliveRef.current) return;
      setAgent(agent);
      setConversationId(conversation.id);
      // Persist before reconciling so an offline reload can still render the
      // cached conversation even if flush/pull below fails.
      await db.saveAgent(agent);
      await db.saveConversationId(conversation.id);
      if (!aliveRef.current) return;
      // The shell only needs the agent + conversation. Render it now; the
      // flush/pull reconciliation can take two more WAN round trips and must
      // not hold the chat behind a spinner.
      setBooted(true);
      await sync.flush();
      await sync.pull();
      if (!aliveRef.current) return;
      setSyncVersion((v) => v + 1);
    } catch (error) {
      if (!aliveRef.current) return;
      // A 401/403 means this device is not paired: do not resurrect a stale
      // cache. Any other failure (offline, core unreachable) hydrates the
      // cached agent + conversation so offline reloads keep their history and
      // can queue messages for the next flush.
      if (!(error instanceof CoreError && (error.status === 401 || error.status === 403))) {
        const [cachedAgent, cachedConversationId] = await Promise.all([
          db.getAgent(),
          db.getConversationId(),
        ]);
        if (!aliveRef.current) return;
        if (cachedAgent) setAgent(cachedAgent);
        if (cachedConversationId) setConversationId(cachedConversationId);
      }
    } finally {
      if (aliveRef.current) setBooted(true);
    }
  }, [client, db, sync]);

  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);

  const setServerUrl = useCallback(async (newUrl: string) => {
    applyServerSelection(newUrl, serverUrl);
    const resolved = coreBaseUrl();
    client.setBaseUrl?.(resolved);
    setServerUrlState(resolved);
  }, [client, serverUrl]);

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
    applyServerSelection(newUrl, coreBaseUrl());
  },
};

export function useCore(): CoreContextValue {
  const ctx = useContext(CoreContext);
  return ctx ?? DEFAULT_FALLBACK_CORE;
}
