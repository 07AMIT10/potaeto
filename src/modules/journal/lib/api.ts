/**
 * Typed Journal API on top of `CoreClient`, mirroring `MovementApi`.
 *
 * Endpoints follow the frozen Task 2 contract: `POST /v1/journal/sessions`,
 * `HEAD|PUT /v1/journal/sessions/{entryId}/segments/{seq}` (PUT carries the
 * `X-Segment-Id`/`X-Sha256` headers), `POST .../complete`, and
 * `GET /v1/journal/sessions` (whose `backup_verified_at` gates device-copy
 * clearing). The base URL defaults to `resolveCoreBaseUrl()` and every call
 * reuses the client's paired-device bearer + credentials, exactly like the
 * movement client.
 */

import { CoreClient, CoreError } from '@/lib/core/client';
import { resolveCoreBaseUrl } from '@/lib/core/config';
import type {
  CompleteSessionInput,
  CompleteSessionResult,
  CreateJournalSessionInput,
  HeadSegmentResult,
  JournalEntryDetail,
  JournalLiveBubbleInput,
  JournalMediaTicket,
  JournalSegmentDuration,
  JournalServerSession,
  JournalSettings,
  JournalSummaryView,
  JournalTranscriptWord,
  PutSegmentAck,
  SummaryStatus,
  TranscriptStatus,
} from './types';

export {
  PENDING_DELETES_STORAGE_KEY,
  addPendingDelete,
  drainPendingDeletes,
  enqueuePendingDelete,
  queuePendingDelete,
  readPendingDeletes,
  removePendingDelete,
  writePendingDeletes,
} from './pendingDeletes';
export type { PendingDeleteApi } from './pendingDeletes';

type Wire = Record<string, unknown>;

function isRecord(value: unknown): value is Wire {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function wire(value: unknown): Wire {
  return isRecord(value) ? value : {};
}

function str(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value : null;
}

function text(value: unknown, fallback = ''): string {
  return typeof value === 'string' ? value : fallback;
}

function num(value: unknown, fallback = 0): number {
  const parsed = typeof value === 'string' ? Number(value) : value;
  return typeof parsed === 'number' && Number.isFinite(parsed) ? parsed : fallback;
}

function integer(value: unknown, fallback = 0): number {
  return Math.trunc(num(value, fallback));
}

function rowsOf(value: unknown, ...keys: string[]): unknown[] {
  if (Array.isArray(value)) return value;
  if (isRecord(value)) {
    for (const key of keys) {
      if (Array.isArray(value[key])) return value[key];
    }
  }
  return [];
}

function statusOf(value: unknown): 'pending' | 'done' | 'failed' {
  return value === 'done' || value === 'failed' ? value : 'pending';
}

function parseMaybeJson(value: unknown): unknown {
  if (typeof value !== 'string') return value;
  const trimmed = value.trim();
  if (!trimmed) return value;
  try {
    return JSON.parse(trimmed) as unknown;
  } catch {
    return value;
  }
}

function stringList(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value
    .map((v) => (typeof v === 'string' ? v : null))
    .filter((v): v is string => v !== null && v.trim().length > 0);
}

function parseSummary(raw: unknown): JournalSummaryView | null {
  const parsed = parseMaybeJson(raw);
  if (typeof parsed === 'string') {
    return parsed.trim()
      ? { text: parsed, facts: [], people: [], openLoops: [], verbatimQuote: null, moodLanguage: null }
      : null;
  }
  if (!isRecord(parsed)) return null;
  const summary: JournalSummaryView = {
    text: str(parsed.text) ?? str(parsed.summary_text),
    facts: stringList(parsed.facts),
    people: stringList(parsed.people),
    openLoops: stringList(parsed.open_loops ?? parsed.openLoops),
    verbatimQuote: str(
      parsed.one_verbatim_quote ?? parsed.verbatim_quote ?? parsed.verbatimQuote,
    ),
    moodLanguage: str(parsed.mood_language ?? parsed.moodLanguage),
  };
  const empty =
    !summary.text &&
    summary.facts.length === 0 &&
    summary.people.length === 0 &&
    summary.openLoops.length === 0 &&
    !summary.verbatimQuote &&
    !summary.moodLanguage;
  return empty ? null : summary;
}

function summaryTextOf(summary: JournalSummaryView | null): string | null {
  if (!summary) return null;
  return (
    summary.text ??
    summary.facts[0] ??
    summary.openLoops[0] ??
    summary.verbatimQuote ??
    summary.moodLanguage
  );
}

function parseTranscriptWords(raw: unknown): JournalTranscriptWord[] {
  const parsed = parseMaybeJson(raw);
  if (!Array.isArray(parsed)) return [];
  const words: JournalTranscriptWord[] = [];
  for (const item of parsed) {
    if (!isRecord(item)) continue;
    const start = num(item.start ?? item.start_sec ?? item.startSec ?? item.t, Number.NaN);
    const end = num(item.end ?? item.end_sec ?? item.endSec, Number.NaN);
    const wordText = str(item.text ?? item.word ?? item.token);
    if (!Number.isFinite(start) || !wordText) continue;
    words.push({
      start,
      end: Number.isFinite(end) ? end : start,
      text: wordText,
    });
  }
  return words.sort((a, b) => a.start - b.start);
}

function unwrapEntryRow(raw: unknown): Wire {
  if (isRecord(raw)) {
    for (const key of ['entry', 'session', 'data']) {
      if (isRecord(raw[key])) return raw[key] as Wire;
    }
  }
  return wire(raw);
}

/** Normalize one server entry row into the camelCase client shape. */
export function normalizeJournalServerSession(raw: unknown): JournalServerSession {
  const row = unwrapEntryRow(raw);
  const entryId = str(row.entry_id) ?? str(row.id) ?? '';
  const summary = parseSummary(row.summary_json ?? row.summary);
  const session: JournalServerSession = {
    entryId,
    id: entryId,
    sessionId: str(row.session_id) ?? entryId,
    deviceId: str(row.device_id) ?? '',
    capturedAt: str(row.captured_at) ?? '',
    state: text(row.state, 'receiving'),
    transcriptStatus: statusOf(row.transcript_status) as TranscriptStatus,
    summaryStatus: statusOf(row.summary_status) as SummaryStatus,
    backupVerifiedAt: str(row.backup_verified_at),
    offloadedAt: str(row.offloaded_at),
    durationSec: integer(row.duration_sec),
    segmentCount: integer(row.segment_count),
  };
  if ('prompt_text' in row) session.promptText = str(row.prompt_text);
  if (row.energy_1_10 !== undefined && row.energy_1_10 !== null) {
    session.energy1To10 = integer(row.energy_1_10);
  }
  if (row.mood_1_5 !== undefined && row.mood_1_5 !== null) {
    session.mood1To5 = integer(row.mood_1_5);
  }
  if ('crisis_flag' in row) {
    session.crisisFlag = row.crisis_flag === true || row.crisis_flag === 1 || row.crisis_flag === '1';
  }
  if ('deleted_at' in row) session.deletedAt = str(row.deleted_at);
  const summaryText = summaryTextOf(summary);
  if (summaryText !== null) session.summaryText = summaryText;
  return session;
}

function parseSegmentDurations(raw: unknown): JournalSegmentDuration[] {
  if (!Array.isArray(raw)) return [];
  const segments: JournalSegmentDuration[] = [];
  for (const item of raw) {
    if (!isRecord(item)) continue;
    segments.push({
      seq: integer(item.seq),
      durationSec: num(item.duration_sec ?? item.durationSec),
    });
  }
  return segments.sort((a, b) => a.seq - b.seq);
}

/** Normalize `GET /sessions/{entryId}` into the detail shape the UI consumes. */
export function normalizeJournalEntryDetail(raw: unknown): JournalEntryDetail {
  const row = unwrapEntryRow(raw);
  const base = normalizeJournalServerSession(row);
  const transcriptValue = row.transcript;
  const transcriptText =
    str(row.transcript_text) ??
    (typeof transcriptValue === 'string' ? transcriptValue : null) ??
    (isRecord(transcriptValue) ? str(transcriptValue.text) : null) ??
    '';
  const wordsSource =
    row.transcript_words_json ??
    row.transcript_words ??
    row.words ??
    (Array.isArray(transcriptValue) ? transcriptValue : undefined) ??
    (isRecord(transcriptValue) ? transcriptValue.words : undefined);
  return {
    ...base,
    crisisFlag: base.crisisFlag ?? false,
    transcriptText,
    transcriptWords: parseTranscriptWords(wordsSource),
    summary: parseSummary(row.summary_json ?? row.summary),
    segments: parseSegmentDurations(row.segments),
    crisisResources: str(row.crisis_resources),
  };
}

async function errorMessage(response: Response, fallback: string): Promise<string> {
  try {
    const body = (await response.json()) as { detail?: unknown };
    if (typeof body.detail === 'string' && body.detail.trim()) return body.detail;
    if (isRecord(body.detail)) {
      const message = str(body.detail.message);
      if (message) return message;
      const code = str(body.detail.code);
      if (code) return code;
    }
  } catch {
    // Not JSON: keep the status-based fallback.
  }
  return fallback;
}

async function requestJson<T>(
  client: CoreClient,
  path: string,
  init?: RequestInit,
): Promise<T> {
  const response = await client.fetch(path, init);
  if (!response.ok) {
    throw new CoreError(
      await errorMessage(response, `${path} failed (${response.status})`),
      response.status,
    );
  }
  return (await response.json()) as T;
}

export class JournalApi {
  constructor(
    private readonly client: CoreClient = new CoreClient({
      baseUrl: resolveCoreBaseUrl(),
    }),
  ) {}

  getClient(): CoreClient {
    return this.client;
  }

  /** Create (idempotently) the server entry for a local session. */
  async createSession(input: CreateJournalSessionInput): Promise<JournalServerSession> {
    const body: Wire = {
      entry_id: input.entryId,
      device_id: input.deviceId,
      session_id: input.sessionId,
      captured_at: input.capturedAt,
      tz_offset_min: Math.trunc(input.tzOffsetMin),
      modality: input.modality,
    };
    if (input.promptText !== undefined) body.prompt_text = input.promptText;
    if (input.energy1To10 !== undefined) body.energy_1_10 = input.energy1To10;
    if (input.mood1To5 !== undefined) body.mood_1_5 = input.mood1To5;
    const raw = await requestJson<unknown>(this.client, '/v1/journal/sessions', {
      method: 'POST',
      body: JSON.stringify(body),
    });
    return this.withThumbnailUrl(raw, normalizeJournalServerSession(raw));
  }

  /** Every server entry, newest first; carries the backup-verified signal. */
  async listSessions(): Promise<JournalServerSession[]> {
    const raw = await requestJson<unknown>(this.client, '/v1/journal/sessions');
    return rowsOf(raw, 'sessions', 'entries', 'items').map((row) =>
      this.withThumbnailUrl(row, normalizeJournalServerSession(row)),
    );
  }

  async getSession(entryId: string): Promise<JournalServerSession> {
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/journal/sessions/${encodeURIComponent(entryId)}`,
    );
    return this.withThumbnailUrl(raw, normalizeJournalServerSession(raw));
  }

  /** Full entry detail (transcript words, summary, crisis flag) for the detail view. */
  async getSessionDetail(entryId: string): Promise<JournalEntryDetail> {
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/journal/sessions/${encodeURIComponent(entryId)}`,
    );
    return this.withThumbnailUrl(raw, normalizeJournalEntryDetail(raw));
  }

  /**
   * Probe one segment: `{storedBytes, sha256}` for what the server holds.
   *
   * Headers-only contract (real HTTP HEAD responses have no body): the
   * values come from the `x-stored-bytes` / `x-sha256` response headers.
   * Absent or empty headers mean "not stored" → `{0, null}`, as does a
   * 404. This reads no body and invents no fallbacks.
   */
  async headSegment(entryId: string, seq: number): Promise<HeadSegmentResult> {
    const path =
      `/v1/journal/sessions/${encodeURIComponent(entryId)}` +
      `/segments/${encodeURIComponent(String(seq))}`;
    const response = await this.client.fetch(path, { method: 'HEAD' });
    if (response.status === 404) return { storedBytes: 0, sha256: null };
    if (!response.ok) {
      throw new CoreError(
        await errorMessage(response, `${path} failed (${response.status})`),
        response.status,
      );
    }
    const storedRaw = response.headers.get('x-stored-bytes');
    const stored = storedRaw ? Number(storedRaw) : 0;
    return {
      storedBytes: Number.isFinite(stored) ? Math.trunc(stored) : 0,
      sha256: str(response.headers.get('x-sha256')),
    };
  }

  /**
   * Upload one sealed segment. The server fsyncs, verifies SHA-256, and
   * renames into place before ACKing; a hash mismatch is a 422 CoreError
   * here and nothing is ACKed.
   */
  async putSegment(
    entryId: string,
    seq: number,
    blob: Blob,
    opts: { segmentId: string; sha256: string },
  ): Promise<PutSegmentAck> {
    const path =
      `/v1/journal/sessions/${encodeURIComponent(entryId)}` +
      `/segments/${encodeURIComponent(String(seq))}`;
    const raw = await requestJson<unknown>(this.client, path, {
      method: 'PUT',
      body: blob,
      headers: {
        'Content-Type': blob.type || 'application/octet-stream',
        'X-Segment-Id': opts.segmentId,
        'X-Sha256': opts.sha256,
      },
    });
    const row = wire(raw);
    return {
      segmentId: str(row.segment_id) ?? opts.segmentId,
      seq: integer(row.seq, seq),
      sha256: str(row.sha256) ?? opts.sha256,
      storedBytes: integer(row.stored_bytes ?? row.storedBytes),
      duplicate: row.duplicate === true,
    };
  }

  /** Declare the session complete; sent only after every segment ACKs. */
  async completeSession(
    entryId: string,
    input: CompleteSessionInput,
  ): Promise<CompleteSessionResult> {
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/journal/sessions/${encodeURIComponent(entryId)}/complete`,
      {
        method: 'POST',
        body: JSON.stringify({
          duration_sec: Math.trunc(input.durationSec),
          segment_count: Math.trunc(input.segmentCount),
          manifest_sha256: input.manifestSha256,
        }),
      },
    );
    const row = wire(raw);
    return {
      state: text(row.state),
      missingSeqs: rowsOf(row.missing_seqs, 'missingSeqs')
        .map((v) => num(v, Number.NaN))
        .filter(Number.isFinite)
        .map((v) => Math.trunc(v)),
    };
  }

  /** Absolute URL for Range-streamed segment media (`GET .../media/{seq}`). */
  mediaUrl(entryId: string, seq: number, token?: string): string {
    return (
      `${this.client.getBaseUrl()}/v1/journal/sessions/` +
      `${encodeURIComponent(entryId)}/media/${encodeURIComponent(String(seq))}` +
      (token ? `?t=${encodeURIComponent(token)}` : '')
    );
  }

  /**
   * Mint an entry-bound signed media ticket (mirrors the library
   * `getTicket`): a `<video>` element cannot send the device bearer and
   * the Tauri WebView drops the SameSite cookie cross-origin, so
   * playback uses the returned ticketed URL (`?t=…`). One ticket
   * covers every segment of the entry.
   */
  async getMediaTicket(entryId: string): Promise<JournalMediaTicket> {
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/journal/sessions/${encodeURIComponent(entryId)}/media/ticket`,
      { method: 'POST' },
    );
    const row = wire(raw);
    const url = str(row.url) ?? '';
    return {
      entryId: str(row.entry_id) ?? entryId,
      token: str(row.token) ?? '',
      url: url.startsWith('http') ? url : `${this.client.getBaseUrl()}${url}`,
      expiresAt: integer(row.expires_at),
    };
  }

  /**
   * Absolute URL for the entry thumbnail (`GET .../thumbnail`).
   *
   * Auth mirrors `mediaUrl` exactly: with no token, same-origin
   * `<img>` loads carry the HttpOnly device cookie that
   * `require_device` accepts as a fallback to the bearer header. With
   * a minted entry ticket (`?t=…`, same ticket as segment playback)
   * the cross-origin phone WebView `<img>` — which can send neither
   * bearer nor SameSite cookie — authenticates too.
   */
  thumbnailUrl(entryId: string, token?: string): string {
    return (
      `${this.client.getBaseUrl()}/v1/journal/sessions/` +
      `${encodeURIComponent(entryId)}/thumbnail` +
      (token ? `?t=${encodeURIComponent(token)}` : '')
    );
  }

  /**
   * Attach the real thumbnail endpoint URL when the server row carries
   * a pipeline `thumb_path`. The server-side filesystem path itself is
   * never exposed to the client; its presence is only the signal that a
   * thumbnail exists.
   */
  private withThumbnailUrl<T extends JournalServerSession>(
    raw: unknown,
    session: T,
  ): T {
    const row = unwrapEntryRow(raw);
    if (session.entryId && str(row.thumb_path)) {
      session.thumbnailUrl = this.thumbnailUrl(session.entryId);
    }
    return session;
  }

  /** Hard-delete an entry server-side; an already-gone id is success. */
  async deleteSession(entryId: string): Promise<void> {
    const path = `/v1/journal/sessions/${encodeURIComponent(entryId)}`;
    const response = await this.client.fetch(path, { method: 'DELETE' });
    if (!response.ok && response.status !== 404) {
      throw new CoreError(
        await errorMessage(response, `delete session failed (${response.status})`),
        response.status,
      );
    }
  }

  async searchSessions(q: string, limit = 20): Promise<JournalServerSession[]> {
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/journal/search?q=${encodeURIComponent(q)}&limit=${encodeURIComponent(String(limit))}`,
    );
    return rowsOf(raw, 'sessions', 'entries', 'results', 'items').map((row) =>
      this.withThumbnailUrl(row, normalizeJournalServerSession(row)),
    );
  }

  /**
   * Past-year entries from this calendar day. Pass the device's full local
   * date (`YYYY-MM-DD`) so the reference year is right near midnight; a
   * bare `MM-DD` still works via the legacy `today_md` param.
   */
  async onThisDay(today?: string): Promise<JournalServerSession[]> {
    const suffix = !today
      ? ''
      : /^\d{4}-\d{2}-\d{2}$/.test(today)
        ? `?today=${encodeURIComponent(today)}`
        : `?today_md=${encodeURIComponent(today)}`;
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/journal/on-this-day${suffix}`,
    );
    return rowsOf(raw, 'sessions', 'entries', 'results', 'items').map((row) =>
      this.withThumbnailUrl(row, normalizeJournalServerSession(row)),
    );
  }

  /** Persist engaged/pinned live-helper bubbles with the entry. */
  async postLiveBubbles(
    entryId: string,
    bubbles: JournalLiveBubbleInput[],
  ): Promise<void> {
    await requestJson<unknown>(
      this.client,
      `/v1/journal/sessions/${encodeURIComponent(entryId)}/live-bubbles`,
      {
        method: 'POST',
        body: JSON.stringify({
          bubbles: bubbles.map((b) => ({
            category: b.category,
            text: b.text,
            engaged: b.engaged,
            pinned: b.pinned,
            shown_at: b.shownAt,
          })),
        }),
      },
    );
  }

  async getSettings(): Promise<JournalSettings> {
    const row = wire(
      await requestJson<unknown>(this.client, '/v1/journal/settings'),
    );
    return {
      reminderTime: text(row.reminder_time, '21:30'),
      timezone: text(row.timezone, 'UTC'),
    };
  }

  async updateSettings(patch: Partial<JournalSettings>): Promise<JournalSettings> {
    const body: Wire = {};
    if (patch.reminderTime !== undefined) body.reminder_time = patch.reminderTime;
    if (patch.timezone !== undefined) body.timezone = patch.timezone;
    const row = wire(
      await requestJson<unknown>(this.client, '/v1/journal/settings', {
        method: 'PUT',
        body: JSON.stringify(body),
      }),
    );
    return {
      reminderTime: text(row.reminder_time, patch.reminderTime ?? '21:30'),
      timezone: text(row.timezone, patch.timezone ?? 'UTC'),
    };
  }

  /** Rotate the calendar capability token; the raw token is returned once. */
  async rotateReminderToken(): Promise<string> {
    const row = wire(
      await requestJson<unknown>(
        this.client,
        '/v1/journal/settings/reminder-token/rotate',
        { method: 'POST' },
      ),
    );
    return str(row.token) ?? '';
  }

  /** Subscription URL for the read-only `.ics` feed (calendar clients send no auth). */
  reminderIcsUrl(token: string): string {
    return `${this.client.getBaseUrl()}/v1/journal/reminder.ics?token=${encodeURIComponent(token)}`;
  }
}
