/**
 * Bridge to the local `tauri-plugin-journal` plugin.
 *
 * This module is the only place that knows the plugin's command names and
 * payload shape. It is safe to import on the web: nothing touches
 * `@tauri-apps/api/core` until `loadJournalBridge()` is awaited, and on
 * anything other than the Android Tauri WebView that call rejects with a
 * `JournalUnavailableError` (`code === 'unavailable'`).
 *
 * Unlike movement, recording is never gated on configuration (spec §6.3):
 * `loadJournalBridge()` hands the core URL / device token from
 * `localStorage` to the native side best-effort when both are present, and
 * `sealSegment` works whether or not pairing has happened yet.
 *
 * The session/segment types below mirror the merged Task 5 vault types
 * (`src/modules/journal/lib/types.ts`) field-for-field; the controller dedupes the
 * imports at merge time.
 */

import { resolveCoreBaseUrl } from '@/lib/core/config';
import { isTauri } from '@/lib/native/platform';

const PLUGIN = 'journal';

/** localStorage keys written during pairing / server settings. */
export const JOURNAL_CORE_URL_KEY = 'potaeto_core_url';
export const JOURNAL_DEVICE_TOKEN_KEY = 'potaeto_device_token';

/** Commands registered by the Rust bridge. */
export const JOURNAL_COMMANDS = {
  configure: `plugin:${PLUGIN}|configure`,
  createSession: `plugin:${PLUGIN}|create_session`,
  updateSession: `plugin:${PLUGIN}|update_session`,
  sealSegment: `plugin:${PLUGIN}|seal_segment`,
  listSessions: `plugin:${PLUGIN}|list_sessions`,
  getSession: `plugin:${PLUGIN}|get_session`,
  getSegment: `plugin:${PLUGIN}|get_segment`,
  listTombstones: `plugin:${PLUGIN}|list_tombstones`,
  markAcked: `plugin:${PLUGIN}|mark_acked`,
  clearBackedUp: `plugin:${PLUGIN}|clear_backed_up`,
  deleteSession: `plugin:${PLUGIN}|delete_session`,
  recover: `plugin:${PLUGIN}|recover`,
  exportSession: `plugin:${PLUGIN}|export_session`,
  scheduleReminder: `plugin:${PLUGIN}|schedule_reminder`,
  cancelReminder: `plugin:${PLUGIN}|cancel_reminder`,
} as const;

/** Event name for `addPluginListener('journal', 'recover')`. */
export const JOURNAL_RECOVER_EVENT = 'recover';

/** Error code used when the native plugin cannot be reached. */
export const JOURNAL_UNAVAILABLE_CODE = 'unavailable';

/** Error code used when the core URL / device token are missing. */
export const JOURNAL_UNCONFIGURED_CODE = 'unconfigured';

/** Error code used when the native vault is at its byte cap. */
export const JOURNAL_VAULT_FULL_CODE = 'vault_full';

/** Core URL + bearer token handed to the native side. */
export interface JournalCoreConfig {
  baseUrl: string;
  token: string;
}

export interface JournalPluginListenerHandle {
  unregister: () => Promise<void> | void;
}

// -- Merged Task 5 shapes (field-for-field; deduped at merge) ------------------

/** Entry states (spec §6.4): the only honest vocabulary for sync health. */
export type SessionState =
  | 'recording'
  | 'on_device'
  | 'syncing'
  | 'server_verified'
  | 'offloaded';

export type TranscriptStatus = 'pending' | 'done' | 'failed';
export type JournalModality = 'video' | 'audio_only';

/** One sealed 30-second segment, as persisted by a vault. */
export interface JournalSegmentMeta {
  seq: number;
  /** Deterministic identity: `deviceId:sessionId:seq`. */
  segmentId: string;
  /** Device wall-clock ISO-8601 at segment start; never rewritten. */
  startedWallIso: string;
  mime: string;
  bytes: number;
  /** Actual recorded extent in seconds when stamped by the recorder. */
  durationSec?: number;
}

/** A sealed segment handed from the recorder to a vault. */
export interface SealedSegment {
  meta: JournalSegmentMeta;
  blob: Blob;
}

/**
 * The on-device session record both vaults persist. Mirrors merged Task 5
 * `JournalSessionRecord` exactly (the controller dedupes at merge).
 */
export interface JournalSessionRecord {
  /** Local session id; also submitted to the server as `entry_id`. */
  id: string;
  deviceId: string;
  /** ISO-8601 device wall-clock capture instant. */
  capturedAt: string;
  /** Minutes east of UTC at capture (display/grouping only). */
  tzOffsetMin: number;
  modality: JournalModality;
  promptText: string | null;
  energy1To10: number | null;
  mood1To5: number | null;
  durationSec: number;
  segments: JournalSegmentMeta[];
  syncedSeqs: number[];
  clearedSeqs: number[];
  syncState: SessionState;
  transcriptStatus: TranscriptStatus;
  /** Server entry id; equals `id` for sessions created by this stack. */
  entryId: string | null;
  /** Set server-side once the offsite backup is read-back verified. */
  backupVerifiedAt: string | null;
  offloadedAt: string | null;
}

/** Seed metadata for `createSession` (merged `CreateJournalSessionMeta`). */
export interface CreateJournalSessionMeta {
  id: string;
  deviceId: string;
  /** ISO-8601 device wall-clock capture instant (session start). */
  capturedAt: string;
  tzOffsetMin?: number;
  modality?: JournalModality;
  promptText?: string | null;
  /** `recording` when seeded at record start; defaults to `recording`. */
  syncState?: SessionState;
}

/** Display/metadata patch (merged `JournalSessionPatch`). */
export interface JournalSessionPatch {
  deviceId?: string;
  capturedAt?: string;
  tzOffsetMin?: number;
  modality?: JournalModality;
  promptText?: string | null;
  energy1To10?: number | null;
  mood1To5?: number | null;
  durationSec?: number;
  syncState?: SessionState;
  transcriptStatus?: TranscriptStatus;
  entryId?: string | null;
}

/** A live segment row as reported by the native store (meta plus store fields). */
export interface JournalSegmentRecord extends JournalSegmentMeta {
  sha256: string | null;
  path: string | null;
  state: string;
  acked: boolean;
  backupCleared: boolean;
}

/** Session record as returned by the bridge (segments carry native extras). */
export type NativeJournalSessionRecord = Omit<JournalSessionRecord, 'segments'> & {
  segments: JournalSegmentRecord[];
};

/** Reply of `seal_segment`. */
export interface SealedSegmentResult {
  sha256: string;
  bytes: number;
  path: string;
}

/** Reply of `recover`; counts the UI surfaces verbatim (spec §6.1). */
export interface RecoverResult {
  adopted: number;
  dropped: number;
  partial: number;
}

/** Reply of `export_session`. */
export interface ExportSessionResult {
  path: string;
}

/** Reply of `get_segment`: raw bytes plus container mime. */
export interface SegmentBytesResult {
  bytes: number[];
  mime: string;
}

/** Payload of `seal_segment`; the native side owns write/fsync/hash/manifest. */
export interface SealSegmentInput {
  sessionId: string;
  seq: number;
  segmentId: string;
  fileName: string;
  mime: string;
  startedWallIso: string;
  durationSec?: number;
  bytes: number[];
}

/** The bridge surface, mirroring the command names one-for-one. */
export interface JournalBridge {
  configure: (baseUrl: string, token: string) => Promise<{ configured: boolean }>;
  createSession: (meta: CreateJournalSessionMeta) => Promise<NativeJournalSessionRecord>;
  updateSession: (
    id: string,
    patch: JournalSessionPatch,
  ) => Promise<NativeJournalSessionRecord | null>;
  sealSegment: (input: SealSegmentInput) => Promise<SealedSegmentResult>;
  listSessions: () => Promise<NativeJournalSessionRecord[]>;
  getSession: (sessionId: string) => Promise<NativeJournalSessionRecord | null>;
  getSegment: (sessionId: string, seq: number) => Promise<SegmentBytesResult | null>;
  listTombstones: () => Promise<string[]>;
  markAcked: (sessionId: string, seqs: number[]) => Promise<void>;
  clearBackedUp: (sessionId: string, seqs: number[]) => Promise<void>;
  deleteSession: (sessionId: string) => Promise<void>;
  recover: () => Promise<RecoverResult>;
  exportSession: (sessionId: string) => Promise<ExportSessionResult>;
  scheduleReminder: (hour: number, minute: number, timezone: string) => Promise<void>;
  cancelReminder: () => Promise<void>;
  /** Subscribes to the `recover` event emitted by the plugin's `load()`. */
  onRecover: (callback: (result: RecoverResult) => void) => Promise<JournalPluginListenerHandle>;
}

/** Rejection type for callers outside the Android app. */
export class JournalUnavailableError extends Error {
  readonly code = JOURNAL_UNAVAILABLE_CODE;

  constructor(message = 'journal plugin unavailable outside the Android app') {
    super(message);
    this.name = 'JournalUnavailableError';
  }
}

/**
 * Rejection type for an explicit `configure` before the core URL and device
 * token are set. Sealing never raises this: recording is not gated on pairing.
 */
export class JournalConfigurationError extends Error {
  readonly code = JOURNAL_UNCONFIGURED_CODE;

  constructor(message = 'journal: set the core URL and pair this device before configuring') {
    super(message);
    this.name = 'JournalConfigurationError';
  }
}

/**
 * The native vault refused a segment because the phone cap (1 GiB) would be
 * exceeded. `currentBytes` is the native total when it reported one.
 */
export class JournalVaultFullError extends Error {
  readonly code = JOURNAL_VAULT_FULL_CODE;
  readonly currentBytes: number | null;

  constructor(message = 'journal: phone vault is full', currentBytes: number | null = null) {
    super(message);
    this.name = 'JournalVaultFullError';
    this.currentBytes = currentBytes;
  }
}

/**
 * Reads the pairing values the rest of the app writes to `localStorage`.
 * `potaeto_core_url` is the explicit server override; when it is absent the
 * Tauri companion default applies, exactly like `CoreProvider`.
 */
export function readJournalConfig(): JournalCoreConfig | null {
  if (typeof window === 'undefined') return null;
  try {
    const explicit = window.localStorage.getItem(JOURNAL_CORE_URL_KEY)?.trim() ?? '';
    const baseUrl = (explicit || resolveCoreBaseUrl()).replace(/\/+$/, '');
    const token = window.localStorage.getItem(JOURNAL_DEVICE_TOKEN_KEY)?.trim() ?? '';
    if (!baseUrl || !token) return null;
    return { baseUrl, token };
  } catch {
    // Storage can be blocked in a hardened WebView.
    return null;
  }
}

/** True when the app is running inside any Tauri WebView. */
export function isTauriRuntime(): boolean {
  return isTauri();
}

/** True when the WebView reports an Android user agent. */
export function isAndroidRuntime(): boolean {
  return (
    typeof navigator !== 'undefined' && /android/i.test(navigator.userAgent ?? '')
  );
}

/** The native segment store only exists on Android. */
export function isJournalNativeAvailable(): boolean {
  return isTauriRuntime() && isAndroidRuntime();
}

function nonNegativeInt(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0
    ? Math.floor(value)
    : 0;
}

function stringOrEmpty(value: unknown): string {
  return typeof value === 'string' ? value : '';
}

function intOrNull(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? Math.floor(value) : null;
}

function seqList(value: unknown): number[] {
  if (!Array.isArray(value)) return [];
  const out = value.filter(
    (v): v is number => typeof v === 'number' && Number.isFinite(v) && v >= 0,
  );
  return [...new Set(out.map((v) => Math.floor(v)))].sort((a, b) => a - b);
}

const SESSION_STATES: ReadonlySet<string> = new Set([
  'recording',
  'on_device',
  'syncing',
  'server_verified',
  'offloaded',
]);

/** Coerces one native segment row; returns `null` for unusable rows. */
export function normalizeJournalSegmentRecord(raw: unknown): JournalSegmentRecord | null {
  const value = (raw ?? {}) as Record<string, unknown>;
  const seq = value.seq;
  if (typeof seq !== 'number' || !Number.isFinite(seq) || seq < 0) return null;
  const durationSec = value.durationSec;
  return {
    seq: Math.floor(seq),
    segmentId: stringOrEmpty(value.segmentId),
    startedWallIso: stringOrEmpty(value.startedWallIso),
    mime: stringOrEmpty(value.mime),
    bytes: nonNegativeInt(value.bytes),
    ...(typeof durationSec === 'number' && Number.isFinite(durationSec) && durationSec >= 0
      ? { durationSec }
      : {}),
    sha256: typeof value.sha256 === 'string' && value.sha256.length > 0 ? value.sha256 : null,
    path: typeof value.path === 'string' && value.path.length > 0 ? value.path : null,
    state: typeof value.state === 'string' && value.state.length > 0 ? value.state : 'sealed',
    acked: value.acked === true,
    backupCleared: value.backupCleared === true,
  };
}

/**
 * Coerces a native session payload into the merged
 * [`NativeJournalSessionRecord`]. Accepts legacy `sessionId`/`startedWallIso`/
 * `state` aliases; returns `null` when no usable id is present. Missing
 * fields fall back to honest defaults instead of throwing, so an
 * older/newer plugin cannot break the UI. Watermarks fall back to the
 * per-segment acked/backupCleared extras when the lists are absent.
 */
export function normalizeJournalSessionRecord(
  raw: unknown,
): NativeJournalSessionRecord | null {
  const value = (raw ?? {}) as Record<string, unknown>;
  const id =
    typeof value.id === 'string' && value.id.length > 0
      ? value.id
      : typeof value.sessionId === 'string' && value.sessionId.length > 0
        ? value.sessionId
        : null;
  if (!id) return null;

  const rawSegments = Array.isArray(value.segments) ? value.segments : [];
  const segments = rawSegments
    .map((s) => normalizeJournalSegmentRecord(s))
    .filter((s): s is JournalSegmentRecord => s !== null);

  const syncRaw = typeof value.syncState === 'string' ? value.syncState : value.state;
  const syncedSeqs =
    seqList(value.syncedSeqs).length > 0 || Array.isArray(value.syncedSeqs)
      ? seqList(value.syncedSeqs)
      : segments.filter((s) => s.acked).map((s) => s.seq);
  const clearedSeqs =
    seqList(value.clearedSeqs).length > 0 || Array.isArray(value.clearedSeqs)
      ? seqList(value.clearedSeqs)
      : segments.filter((s) => s.backupCleared).map((s) => s.seq);

  const durationRaw = value.durationSec;
  const durationSec =
    typeof durationRaw === 'number' && Number.isFinite(durationRaw) && durationRaw >= 0
      ? durationRaw
      : segments.reduce((sum, s) => sum + (s.durationSec ?? 0), 0);

  return {
    id,
    deviceId:
      typeof value.deviceId === 'string' && value.deviceId.length > 0
        ? value.deviceId
        : 'unknown-device',
    capturedAt:
      typeof value.capturedAt === 'string' && value.capturedAt.length > 0
        ? value.capturedAt
        : stringOrEmpty(value.startedWallIso),
    tzOffsetMin: intOrNull(value.tzOffsetMin) ?? 0,
    modality: value.modality === 'audio_only' ? 'audio_only' : 'video',
    promptText: typeof value.promptText === 'string' ? value.promptText : null,
    energy1To10: intOrNull(value.energy1To10),
    mood1To5: intOrNull(value.mood1To5),
    durationSec,
    segments,
    syncedSeqs,
    clearedSeqs,
    syncState:
      typeof syncRaw === 'string' && SESSION_STATES.has(syncRaw)
        ? (syncRaw as SessionState)
        : 'on_device',
    transcriptStatus:
      value.transcriptStatus === 'done' || value.transcriptStatus === 'failed'
        ? value.transcriptStatus
        : 'pending',
    entryId:
      typeof value.entryId === 'string' && value.entryId.length > 0 ? value.entryId : id,
    backupVerifiedAt:
      typeof value.backupVerifiedAt === 'string' && value.backupVerifiedAt.length > 0
        ? value.backupVerifiedAt
        : null,
    offloadedAt:
      typeof value.offloadedAt === 'string' && value.offloadedAt.length > 0
        ? value.offloadedAt
        : null,
  };
}

/** Coerces a native `recover` reply; every count defaults to 0. */
export function normalizeRecoverResult(raw: unknown): RecoverResult {
  const value = (raw ?? {}) as Record<string, unknown>;
  return {
    adopted: nonNegativeInt(value.adopted),
    dropped: nonNegativeInt(value.dropped),
    partial: nonNegativeInt(value.partial),
  };
}

/** Coerces a native `seal_segment` reply. */
export function normalizeSealedSegmentResult(raw: unknown): SealedSegmentResult {
  const value = (raw ?? {}) as Record<string, unknown>;
  return {
    sha256: stringOrEmpty(value.sha256),
    bytes: nonNegativeInt(value.bytes),
    path: stringOrEmpty(value.path),
  };
}

/** Coerces a native `get_segment` reply; `null` when bytes are unusable. */
export function normalizeSegmentBytesResult(raw: unknown): SegmentBytesResult | null {
  const value = (raw ?? {}) as Record<string, unknown>;
  if (!Array.isArray(value.bytes)) return null;
  const bytes = value.bytes.filter(
    (b): b is number => typeof b === 'number' && Number.isFinite(b),
  );
  if (bytes.length !== value.bytes.length) return null;
  return { bytes: bytes.map((b) => b & 0xff), mime: stringOrEmpty(value.mime) };
}

/** Maps a native rejection to the vault-full error when it is one. */
function mapSealError(error: unknown): unknown {
  const message = typeof error === 'string' ? error : error instanceof Error ? error.message : '';
  if (message.includes(JOURNAL_VAULT_FULL_CODE)) {
    // Native wire string is `vault_full:<totalBytes>`; parse the count by
    // hand (digits only) instead of trusting the surrounding message.
    const at = message.indexOf(JOURNAL_VAULT_FULL_CODE) + JOURNAL_VAULT_FULL_CODE.length;
    let end = at;
    if (message[end] === ':') end += 1;
    const digitsStart = end;
    while (end < message.length && message[end] >= '0' && message[end] <= '9') end += 1;
    const parsed = end > digitsStart ? Number(message.slice(digitsStart, end)) : Number.NaN;
    const currentBytes = Number.isFinite(parsed) ? parsed : null;
    return new JournalVaultFullError(
      'journal: phone vault is full; sync or export before sealing more segments',
      currentBytes,
    );
  }
  return error;
}

function isNotFound(error: unknown, needle: string): boolean {
  const message = error instanceof Error ? error.message : String(error);
  return message.includes(needle);
}

/**
 * Resolve the plugin bridge. The dynamic import keeps `@tauri-apps/api/core`
 * out of the web bundle path and lets Vitest run without Tauri present.
 *
 * When pairing values exist in `localStorage` they are handed to the native
 * side once, best-effort: a failed hand-off must never block recording.
 */
export async function loadJournalBridge(): Promise<JournalBridge> {
  if (!isTauriRuntime()) {
    throw new JournalUnavailableError();
  }
  if (!isAndroidRuntime()) {
    throw new JournalUnavailableError('journal plugin is Android-only');
  }

  const core = await import('@tauri-apps/api/core');
  if (typeof core.invoke !== 'function') {
    throw new Error('tauri invoke is unavailable');
  }

  const invoke = <T>(command: string, args?: Record<string, unknown>) =>
    core.invoke<T>(command, args);

  const config = readJournalConfig();
  if (config) {
    try {
      await invoke(JOURNAL_COMMANDS.configure, {
        baseUrl: config.baseUrl,
        token: config.token,
      });
    } catch {
      // Best-effort: recording and sealing must not depend on pairing.
    }
  }

  return {
    configure: async (baseUrl, token) => {
      if (!baseUrl.trim() || !token.trim()) {
        throw new JournalConfigurationError();
      }
      const reply = (await invoke(JOURNAL_COMMANDS.configure, {
        baseUrl: baseUrl.trim().replace(/\/+$/, ''),
        token: token.trim(),
      })) as Record<string, unknown> | undefined;
      return { configured: reply?.configured !== false };
    },
    createSession: async (meta) => {
      const raw = await invoke<unknown>(JOURNAL_COMMANDS.createSession, {
        id: meta.id,
        deviceId: meta.deviceId,
        capturedAt: meta.capturedAt,
        tzOffsetMin: meta.tzOffsetMin ?? null,
        modality: meta.modality ?? null,
        promptText: meta.promptText ?? null,
        syncState: meta.syncState ?? null,
      });
      const record = normalizeJournalSessionRecord(raw);
      if (!record) throw new Error('journal: create_session returned no session');
      return record;
    },
    updateSession: async (id, patch) => {
      try {
        const raw = await invoke<unknown>(JOURNAL_COMMANDS.updateSession, {
          id,
          deviceId: patch.deviceId ?? null,
          capturedAt: patch.capturedAt ?? null,
          tzOffsetMin: patch.tzOffsetMin ?? null,
          modality: patch.modality ?? null,
          promptText: patch.promptText ?? null,
          hasPromptText: patch.promptText !== undefined,
          energy1To10: patch.energy1To10 ?? null,
          hasEnergy1To10: patch.energy1To10 !== undefined,
          mood1To5: patch.mood1To5 ?? null,
          hasMood1To5: patch.mood1To5 !== undefined,
          durationSec: patch.durationSec ?? null,
          syncState: patch.syncState ?? null,
          transcriptStatus: patch.transcriptStatus ?? null,
          entryId: patch.entryId ?? null,
          hasEntryId: patch.entryId !== undefined,
        });
        return raw == null ? null : normalizeJournalSessionRecord(raw);
      } catch (error) {
        if (isNotFound(error, 'session not found')) return null;
        throw error;
      }
    },
    sealSegment: async (input) => {
      try {
        return normalizeSealedSegmentResult(
          await invoke(JOURNAL_COMMANDS.sealSegment, { ...input }),
        );
      } catch (error) {
        throw mapSealError(error);
      }
    },
    listSessions: async () => {
      const raw = await invoke<unknown>(JOURNAL_COMMANDS.listSessions);
      const rows = Array.isArray(raw) ? raw : [];
      return rows
        .map((r) => normalizeJournalSessionRecord(r))
        .filter((r): r is NativeJournalSessionRecord => r !== null);
    },
    getSession: async (sessionId) => {
      try {
        const raw = await invoke<unknown>(JOURNAL_COMMANDS.getSession, { sessionId });
        return raw == null ? null : normalizeJournalSessionRecord(raw);
      } catch (error) {
        // The native side rejects a missing session with a fixed message.
        if (isNotFound(error, 'session not found')) return null;
        throw error;
      }
    },
    getSegment: async (sessionId, seq) => {
      try {
        const raw = await invoke<unknown>(JOURNAL_COMMANDS.getSegment, { sessionId, seq });
        return raw == null ? null : normalizeSegmentBytesResult(raw);
      } catch (error) {
        if (isNotFound(error, 'segment not found')) return null;
        throw error;
      }
    },
    listTombstones: async () => {
      const raw = await invoke<unknown>(JOURNAL_COMMANDS.listTombstones);
      return Array.isArray(raw)
        ? raw.filter((v): v is string => typeof v === 'string' && v.length > 0)
        : [];
    },
    markAcked: async (sessionId, seqs) => {
      await invoke(JOURNAL_COMMANDS.markAcked, { sessionId, seqs });
    },
    clearBackedUp: async (sessionId, seqs) => {
      await invoke(JOURNAL_COMMANDS.clearBackedUp, { sessionId, seqs });
    },
    deleteSession: async (sessionId) => {
      await invoke(JOURNAL_COMMANDS.deleteSession, { sessionId });
    },
    recover: async () => normalizeRecoverResult(await invoke(JOURNAL_COMMANDS.recover)),
    exportSession: async (sessionId) => {
      const reply = (await invoke(JOURNAL_COMMANDS.exportSession, { sessionId })) as
        | Record<string, unknown>
        | undefined;
      return { path: stringOrEmpty(reply?.path) };
    },
    scheduleReminder: async (hour, minute, timezone) => {
      await invoke(JOURNAL_COMMANDS.scheduleReminder, { hour, minute, timezone });
    },
    cancelReminder: async () => {
      await invoke(JOURNAL_COMMANDS.cancelReminder);
    },
    onRecover: (callback) =>
      core.addPluginListener<unknown>(PLUGIN, JOURNAL_RECOVER_EVENT, (payload) =>
        callback(normalizeRecoverResult(payload)),
      ),
  };
}

/**
 * Convenience wrapper: load the bridge and subscribe to the recovery counts.
 *
 * The plugin emits its `load()` recovery counts on the `recover` event, which
 * a late subscriber may already have missed. So after registering, this
 * helper also runs `recover()` once and delivers whichever result arrives
 * first (event or command reply) exactly once — a late subscriber always
 * receives the outcome. Rejects with `JournalUnavailableError` outside the
 * Android app.
 */
export async function subscribeJournalRecover(
  callback: (result: RecoverResult) => void,
): Promise<JournalPluginListenerHandle> {
  const bridge = await loadJournalBridge();
  let delivered = false;
  const deliver = (result: RecoverResult): void => {
    if (delivered) return;
    delivered = true;
    callback(result);
  };
  const handle = await bridge.onRecover(deliver);
  try {
    deliver(await bridge.recover());
  } catch {
    // The event path may still deliver; registration itself succeeded.
  }
  return handle;
}
