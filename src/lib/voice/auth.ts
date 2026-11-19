/**
 * Shared device-credential helpers for every voice HTTP and WebSocket caller.
 *
 * HTTP requests always send `credentials: 'include'` and, when a device token
 * exists, an `Authorization: Bearer` header. WebSockets offer the
 * `potaeto.v1, <token>` subprotocol pair. A token is never placed in a query
 * string.
 */

import { DEFAULT_REMOTE_CORE_URL, resolveCoreBaseUrl } from '@/lib/core/config';

export const VOICE_WS_SUBPROTOCOL = 'potaeto.v1';
export const VOICE_TOKEN_STORAGE_KEY = 'potaeto_device_token';
export const VOICE_AUTH_REQUIRED_MESSAGE =
  'Voice needs a fresh device pairing. Re-pair this device and try again.';

export const VOICE_AUTH_REQUIRED_EVENT = 'potaeto:voice-auth-required';

/** A `401` from a voice route: the device token is missing, stale, or revoked. */
export class VoiceAuthError extends Error {
  constructor(message: string = VOICE_AUTH_REQUIRED_MESSAGE) {
    super(message);
    this.name = 'VoiceAuthError';
  }
}

/** Explicit token when provided, otherwise the paired device token. */
export function getVoiceToken(explicit?: string): string | null {
  const explicitToken = explicit?.trim();
  if (explicitToken) return explicitToken;

  if (typeof window === 'undefined') return null;
  try {
    const stored = localStorage.getItem(VOICE_TOKEN_STORAGE_KEY)?.trim();
    return stored || null;
  } catch {
    return null;
  }
}

/** Bearer header for a voice request, or an empty object when unpaired. */
export function voiceAuthHeaders(explicit?: string): Record<string, string> {
  const token = getVoiceToken(explicit);
  return token ? { Authorization: `Bearer ${token}` } : {};
}

/** Merge voice credentials into any request init. */
export function voiceRequestInit(init: RequestInit = {}, explicit?: string): RequestInit {
  const headers = new Headers(init.headers);
  const token = getVoiceToken(explicit);
  if (token && !headers.has('Authorization')) {
    headers.set('Authorization', `Bearer ${token}`);
  }
  return { ...init, headers, credentials: 'include' };
}

/** Subprotocol list for a voice WebSocket: marker first, token second. */
export function voiceWebSocketProtocols(explicit?: string): string[] {
  const token = getVoiceToken(explicit);
  return token ? [VOICE_WS_SUBPROTOCOL, token] : [VOICE_WS_SUBPROTOCOL];
}

/** Resolve an `http(s)` core base to a `ws(s)` voice URL without query tokens. */
export function voiceWebSocketUrl(baseUrl: string | undefined, path: string): string {
  let base = baseUrl?.trim() || resolveCoreBaseUrl().trim();
  if (!base && typeof window !== 'undefined') {
    base = window.location.origin;
  }
  base = base || DEFAULT_REMOTE_CORE_URL;

  let url = base
    .replace(/^http:\/\//i, 'ws://')
    .replace(/^https:\/\//i, 'wss://')
    .replace(/\/+$/, '');

  const normalizedPath = path.startsWith('/') ? path : `/${path}`;
  if (!url.endsWith(normalizedPath)) {
    url += normalizedPath;
  }
  return url;
}

/** Map a `401` response to a re-pair error; every other status returns `null`. */
export function voiceAuthErrorFor(response: Response): VoiceAuthError | null {
  return response.status === 401 ? new VoiceAuthError() : null;
}

/**
 * Surface one re-pair message. Callers with UI pass a callback; headless
 * callers log and dispatch a window event that the chat surface listens for.
 */
export function surfaceVoiceAuthError(onAuthError?: (message: string) => void): void {
  if (onAuthError) {
    onAuthError(VOICE_AUTH_REQUIRED_MESSAGE);
    return;
  }

  if (typeof console !== 'undefined') {
    console.warn(`[voice] ${VOICE_AUTH_REQUIRED_MESSAGE}`);
  }

  if (typeof window !== 'undefined' && typeof window.dispatchEvent === 'function') {
    window.dispatchEvent(
      new CustomEvent(VOICE_AUTH_REQUIRED_EVENT, {
        detail: { message: VOICE_AUTH_REQUIRED_MESSAGE },
      })
    );
  }
}
