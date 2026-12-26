/**
 * Pure helpers for the host <-> explainer artifact `papers.v1` postMessage
 * bridge. The artifact runs in an opaque-origin sandboxed iframe, so the host
 * validates `event.source` against the exact iframe contentWindow, enforces the
 * protocol/type allowlist, caps serialized message size, and applies a sliding
 * window rate limit before doing anything with a message.
 */

import {
  ARTIFACT_MESSAGE_TYPES,
  BRIDGE_MAX_BYTES,
  BRIDGE_MAX_MESSAGES_PER_SEC,
  BRIDGE_PROTOCOL,
  type ArtifactMessage,
  type ArtifactMessageType,
  type ArtifactValidationResult,
  type HostMessage,
  type HostMessageType,
} from './types';

const ALLOWED_TYPES = new Set<string>(ARTIFACT_MESSAGE_TYPES);

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/**
 * Validate one incoming window `message` event payload.
 *
 * - both sources must be present and identical (`event.source === iframe.contentWindow`)
 * - data must be a plain object with `protocol === 'papers.v1'`
 * - `type` must be in the artifact allowlist
 * - `payload` must be a plain object or undefined
 * - serialized JSON must be <= 64 KiB
 */
export function validateArtifactMessage(
  data: unknown,
  expectedSource: MessageEventSource | null,
  eventSource: MessageEventSource | null,
): ArtifactValidationResult {
  if (!expectedSource || !eventSource) {
    return { ok: false, reason: 'missing_source' };
  }
  if (eventSource !== expectedSource) {
    return { ok: false, reason: 'source_mismatch' };
  }
  if (!isRecord(data)) {
    return { ok: false, reason: 'invalid_message' };
  }
  if (data.protocol !== BRIDGE_PROTOCOL) {
    return { ok: false, reason: 'invalid_protocol' };
  }
  if (typeof data.type !== 'string' || !ALLOWED_TYPES.has(data.type)) {
    return { ok: false, reason: 'invalid_type' };
  }
  const rawPayload = data.payload;
  if (rawPayload !== undefined && !isRecord(rawPayload)) {
    return { ok: false, reason: 'invalid_payload' };
  }
  let serialized: string | undefined;
  try {
    serialized = JSON.stringify(data);
  } catch {
    return { ok: false, reason: 'unserializable' };
  }
  if (serialized === undefined) {
    return { ok: false, reason: 'unserializable' };
  }
  if (serialized.length > BRIDGE_MAX_BYTES) {
    return { ok: false, reason: 'message_too_large' };
  }
  const message: ArtifactMessage = {
    protocol: BRIDGE_PROTOCOL,
    type: data.type as ArtifactMessageType,
    ...(rawPayload !== undefined ? { payload: rawPayload } : {}),
  };
  return { ok: true, message };
}

export interface BridgeRateLimiter {
  /** Record one message arrival; false when over the limit. */
  allow(at?: number): boolean;
  reset(): void;
  /** Number of timestamps currently inside the window. */
  count(): number;
}

/**
 * Sliding-window limiter (default 30 messages per rolling second). Accepts an
 * optional timestamp for deterministic tests.
 */
export function createBridgeRateLimiter(
  maxPerSec: number = BRIDGE_MAX_MESSAGES_PER_SEC,
  now: () => number = () => Date.now(),
): BridgeRateLimiter {
  const limit = Math.max(0, Math.trunc(maxPerSec));
  const stamps: number[] = [];
  const prune = (at: number): void => {
    const cutoff = at - 1000;
    while (stamps.length > 0 && stamps[0] <= cutoff) stamps.shift();
  };
  return {
    allow(at?: number): boolean {
      const timestamp = at ?? now();
      prune(timestamp);
      if (stamps.length >= limit) return false;
      stamps.push(timestamp);
      return true;
    },
    reset(): void {
      stamps.length = 0;
    },
    count(): number {
      return stamps.length;
    },
  };
}

/** Build a host -> artifact message envelope with protocol `papers.v1`. */
export function buildHostMessage<T extends HostMessageType>(
  type: T,
  payload: Record<string, unknown> = {},
): HostMessage<T> {
  return {
    protocol: BRIDGE_PROTOCOL,
    type,
    payload,
  };
}

/**
 * Extract a best-effort display string from an artifact payload for the side
 * panel (selection explanations, insight drafts). Pure and tolerant.
 */
export function payloadText(
  payload: Record<string, unknown> | undefined,
  keys: readonly string[],
): string {
  if (!payload) return '';
  for (const key of keys) {
    const value = payload[key];
    if (typeof value === 'string' && value.trim()) return value.trim();
    if (Array.isArray(value)) {
      const joined = value
        .filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
        .join('\n');
      if (joined) return joined;
    }
  }
  return '';
}
