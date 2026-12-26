/**
 * Client-side live-helper gating (spec §7.3) for the Self Journal.
 *
 * The gate decides — before any network beyond the host's own Whisper
 * worker — whether a finished transcript chunk may trigger a bubble
 * request: first bubble after 75 s, bubbles ≥60 s apart (doubling on
 * repeated ignores), ≥25 new words since the last bubble, one request
 * in flight, stale (>20 s) or overtaken (>15 s new speech) results
 * dropped, at most 5 bubbles per session, per-category auto-mute, and
 * "engaged" when ≥8 s of speech follows a bubble within 45 s.
 */

import { CoreClient } from '@/lib/core/client';
import { resolveCoreBaseUrl } from '@/lib/core/config';
import { postVoiceTranscribe } from '@/modules/voice';
import type { JournalLiveBubbleInput } from './types';

export type BubbleCategory = 'why' | 'how_long' | 'reflect' | 'memory' | 'example';

export interface LiveBubble {
  category: string;
  text: string;
  /** Epoch ms (from the injected clock) when the bubble was shown. */
  shownAt: number;
  engaged: boolean;
  pinned: boolean;
}

export interface BubbleRequest {
  /** Last ~1500 chars of transcript; the server truncates defensively. */
  transcriptTail: string;
  /** The last few bubbles with engaged/ignored status, oldest first. */
  bubbles: Array<{ category: string; text: string; engaged: boolean }>;
  mutedCategories: string[];
  newWords: number;
}

export type LiveBubbleServerReply =
  | { action: 'bubble'; category: string; text: string }
  | { action: 'skip' }
  | null
  | undefined;

export interface LiveBubbleGateDeps {
  now: () => number;
  /** Posts a WAV chunk to the host's `/v1/voice/transcribe`; returns text. */
  transcribeChunk: (wav: Blob) => Promise<string>;
  /** Posts the gated request to the Task 8 bubble endpoint. */
  askServer: (req: BubbleRequest) => Promise<LiveBubbleServerReply>;
  sessionId?: string;
  /** When false, `consider` never touches the network (default true). */
  enabled?: boolean;
}

export const FIRST_BUBBLE_MS = 75_000;
export const BASE_INTERVAL_MS = 60_000;
export const MAX_INTERVAL_MS = 240_000;
export const MIN_NEW_WORDS = 25;
export const MAX_BUBBLES = 5;
export const STALE_MS = 20_000;
/**
 * RecordScreen ask-race budget. Real generation routinely exceeds the
 * old 2 s race (which dropped almost every reply); 15 s leaves
 * headroom while `STALE_MS` (20 s) still guards relevance.
 */
export const LIVE_BUBBLE_ASK_TIMEOUT_MS = 15_000;
export const ENGAGE_WINDOW_MS = 45_000;
export const ENGAGE_SPEECH_MS = 8_000;
export const INTERVENING_SPEECH_MS = 15_000;
export const HOLD_SPEAKING_DROP_MS = 5_000;
export const FOLLOW_UP_MS = 35_000;
export const BUBBLE_CATEGORIES: readonly string[] = [
  'why',
  'how_long',
  'reflect',
  'memory',
  'example',
];

function wordCount(text: string): number {
  return text.trim() ? text.trim().split(/\s+/).length : 0;
}

/** Default `transcribeChunk`: batch Whisper on the user's own host. */
export function defaultTranscribeChunk(wav: Blob): Promise<string> {
  return postVoiceTranscribe(wav, { filename: 'chunk.wav' });
}

/**
 * Default `askServer`: device-authed POST to the bubble endpoint.
 *
 * Goes through `CoreClient.fetch` (the same authenticated helper every
 * typed journal call uses via `JournalApi`): it adds the
 * `potaeto_device_token` bearer when one is stored and keeps
 * `credentials: 'include'` for the laptop cookie flow. Cross-origin in
 * the Tauri WebView the HttpOnly cookie is withheld, so the bearer is
 * what authenticates the request there.
 */
export async function defaultAskServer(
  sessionId: string | undefined,
  req: BubbleRequest,
): Promise<LiveBubbleServerReply> {
  const client = new CoreClient({ baseUrl: resolveCoreBaseUrl() });
  const response = await client.fetch('/v1/journal/live-bubble', {
    method: 'POST',
    body: JSON.stringify({
      session_id: sessionId ?? '',
      transcript_tail: req.transcriptTail.slice(-1500),
      bubbles: req.bubbles,
      muted_categories: req.mutedCategories,
    }),
  });
  if (!response.ok) {
    throw new Error(`live-bubble failed: ${response.status}`);
  }
  return (await response.json()) as LiveBubbleServerReply;
}

export class LiveBubbleGate {
  private readonly deps: LiveBubbleGateDeps;
  private sessionStartMs: number;
  private transcriptTail = '';
  private wordsSinceBubble = 0;
  private inFlight = false;
  private shownCount = 0;
  private lastShownAt: number | null = null;
  private lastBubble: LiveBubble | null = null;
  private history: LiveBubble[] = [];
  private intervalMs = BASE_INTERVAL_MS;
  private consecutiveIgnores = 0;
  private categoryIgnores = new Map<string, number>();
  private muted = new Set<string>();
  private interveningSpeechMs = 0;
  private speakingSinceMs: number | null = null;
  private lastSpeechAtMs: number | null = null;
  private held: { bubble: LiveBubble; heldAtMs: number } | null = null;
  private followUpEligible = false;
  private enabled: boolean;

  constructor(deps: LiveBubbleGateDeps) {
    this.deps = deps;
    this.enabled = deps.enabled ?? true;
    this.sessionStartMs = deps.now();
  }

  setEnabled(enabled: boolean): void {
    this.enabled = enabled;
  }

  isEnabled(): boolean {
    return this.enabled;
  }

  getMutedCategories(): string[] {
    return [...this.muted];
  }

  get bubblesShown(): number {
    return this.shownCount;
  }

  /** Record that the user started speaking (drives the mid-flow hold). */
  noteSpeech(): void {
    const nowMs = this.deps.now();
    if (this.speakingSinceMs === null) this.speakingSinceMs = nowMs;
    this.lastSpeechAtMs = nowMs;
  }

  noteSpeechEnded(): void {
    this.speakingSinceMs = null;
    this.lastSpeechAtMs = this.deps.now();
  }

  /** Accrue speech that intervened while a request was in flight. */
  noteSpeechDuration(ms: number): void {
    if (this.inFlight) this.interveningSpeechMs += Math.max(0, ms);
  }

  private isSpeakingNow(): boolean {
    if (this.speakingSinceMs !== null) return true;
    if (this.lastSpeechAtMs === null) return false;
    return this.deps.now() - this.lastSpeechAtMs < 1000;
  }

  /**
   * Consider one finished chunk. Accepts raw transcript text (tests and
   * already-transcribed chunks) or a WAV Blob (transcribed here via the
   * injected `transcribeChunk`, which posts to the host Whisper worker).
   */
  async consider(input: string | Blob): Promise<LiveBubble | null> {
    if (!this.enabled) return null;
    const text = typeof input === 'string' ? input : await this.deps.transcribeChunk(input);
    const trimmed = text.trim();
    this.transcriptTail = `${this.transcriptTail} ${trimmed}`.trim().slice(-1500);
    this.wordsSinceBubble += wordCount(trimmed);

    const nowMs = this.deps.now();
    if (this.shownCount >= MAX_BUBBLES) return null;
    if (nowMs - this.sessionStartMs < FIRST_BUBBLE_MS && this.shownCount === 0) return null;
    if (this.lastShownAt !== null) {
      const required = this.followUpEligible ? Math.min(this.intervalMs, FOLLOW_UP_MS) : this.intervalMs;
      if (nowMs - this.lastShownAt < required) return null;
    }
    if (this.wordsSinceBubble < MIN_NEW_WORDS) return null;
    if (this.inFlight) return null;

    this.inFlight = true;
    this.interveningSpeechMs = 0;
    const requestStartMs = nowMs;
    let reply: LiveBubbleServerReply;
    try {
      const handled = this.consumeHeldIfReady();
      if (handled) {
        this.inFlight = false;
        return handled;
      }
      reply = await this.deps.askServer({
        transcriptTail: this.transcriptTail,
        bubbles: this.history.slice(-6).map((b) => ({
          category: b.category,
          text: b.text,
          engaged: b.engaged,
        })),
        mutedCategories: [...this.muted],
        newWords: this.wordsSinceBubble,
      });
    } catch {
      this.inFlight = false;
      return null;
    }
    this.inFlight = false;

    const settledMs = this.deps.now();
    if (settledMs - requestStartMs > STALE_MS) return null;
    if (this.interveningSpeechMs > INTERVENING_SPEECH_MS) return null;
    if (!reply || reply.action !== 'bubble') return null;
    const bubble: LiveBubble = {
      category: reply.category,
      text: reply.text.trim(),
      shownAt: settledMs,
      engaged: false,
      pinned: false,
    };
    if (!bubble.text || !BUBBLE_CATEGORIES.includes(bubble.category)) return null;
    if (this.muted.has(bubble.category)) return null;

    if (this.isSpeakingNow()) {
      this.held = { bubble, heldAtMs: settledMs };
      return null;
    }
    this.recordShown(bubble);
    return bubble;
  }

  private consumeHeldIfReady(): LiveBubble | null {
    if (!this.held) return null;
    const ready = this.flushHeld();
    return ready;
  }

  /** Return a held bubble once speech stops; drop it if speech persists. */
  flushHeld(): LiveBubble | null {
    if (!this.held) return null;
    const nowMs = this.deps.now();
    const age = nowMs - this.held.heldAtMs;
    if (this.isSpeakingNow()) {
      if (age > HOLD_SPEAKING_DROP_MS) {
        this.held = null;
      }
      return null;
    }
    if (age > HOLD_SPEAKING_DROP_MS) {
      this.held = null;
      return null;
    }
    const bubble = this.held.bubble;
    this.held = null;
    bubble.shownAt = nowMs;
    this.recordShown(bubble);
    return bubble;
  }

  private recordShown(bubble: LiveBubble): void {
    this.shownCount += 1;
    this.lastShownAt = bubble.shownAt;
    this.lastBubble = bubble;
    this.history.push(bubble);
    this.wordsSinceBubble = 0;
    this.followUpEligible = false;
  }

  /** A bubble was dismissed/ignored: backoff and category auto-mute. */
  noteIgnored(bubble?: LiveBubble | null): void {
    const target = bubble ?? this.lastBubble;
    this.consecutiveIgnores += 1;
    if (this.consecutiveIgnores >= 2) {
      this.intervalMs = Math.min(MAX_INTERVAL_MS, this.intervalMs * 2);
      this.consecutiveIgnores = 0;
    }
    if (target) {
      // Repeated ignores of one category (three in a session) mute it;
      // the first two only trigger the interval backoff above.
      const count = (this.categoryIgnores.get(target.category) ?? 0) + 1;
      this.categoryIgnores.set(target.category, count);
      if (count >= 3) this.muted.add(target.category);
    }
  }

  notePinned(bubble?: LiveBubble | null): void {
    const target = bubble ?? this.lastBubble;
    if (target) target.pinned = true;
    this.consecutiveIgnores = 0;
  }

  muteCategory(category: string): void {
    if (category) this.muted.add(category);
  }

  /**
   * `speechMs` of speech that followed the last bubble. Engaged when
   * ≥8 s of speech begins within 45 s of the bubble (spec §7.3).
   */
  noteEngagement(speechMs: number = ENGAGE_SPEECH_MS): void {
    if (!this.lastBubble) return;
    const nowMs = this.deps.now();
    if (nowMs - this.lastBubble.shownAt > ENGAGE_WINDOW_MS) return;
    if (speechMs >= ENGAGE_SPEECH_MS) {
      this.lastBubble.engaged = true;
      this.consecutiveIgnores = 0;
      this.followUpEligible = true;
    }
  }

  /** Engaged/pinned pairs to persist with the entry at stop (never ignored). */
  savableBubbles(): LiveBubble[] {
    return this.history.filter((b) => b.engaged || b.pinned);
  }

  reset(): void {
    this.sessionStartMs = this.deps.now();
    this.transcriptTail = '';
    this.wordsSinceBubble = 0;
    this.inFlight = false;
    this.shownCount = 0;
    this.lastShownAt = null;
    this.lastBubble = null;
    this.history = [];
    this.intervalMs = BASE_INTERVAL_MS;
    this.consecutiveIgnores = 0;
    this.categoryIgnores.clear();
    this.muted.clear();
    this.interveningSpeechMs = 0;
    this.speakingSinceMs = null;
    this.lastSpeechAtMs = null;
    this.held = null;
    this.followUpEligible = false;
  }
}

// ---------------------------------------------------------------------------
// Durable pending-flush queue (fix round 1).
//
// Engaged/pinned bubbles can only be POSTed once the server entry exists
// (the uploader creates it during sync), and a failed POST must not lose
// them. The payload is therefore persisted in a localStorage queue keyed
// by server entry id and retried after the next successful sync for that
// entry. Ignored bubbles never enter the queue (callers pass only the
// gate's `savableBubbles()` payload).
// ---------------------------------------------------------------------------

export const PENDING_BUBBLES_STORAGE_KEY = 'journal_live_bubbles_pending';

export type PendingBubbleQueue = Record<string, JournalLiveBubbleInput[]>;

type BubbleStorage = Pick<Storage, 'getItem' | 'setItem'>;

function bubbleStorage(
  storage?: BubbleStorage | null,
): BubbleStorage | null {
  if (storage !== undefined) return storage;
  return typeof localStorage !== 'undefined' ? localStorage : null;
}

export function readPendingBubbleQueue(
  storage?: BubbleStorage | null,
): PendingBubbleQueue {
  const store = bubbleStorage(storage);
  if (!store) return {};
  try {
    const raw = store.getItem(PENDING_BUBBLES_STORAGE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw) as unknown;
    if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
      return {};
    }
    const queue: PendingBubbleQueue = {};
    for (const [entryId, value] of Object.entries(parsed)) {
      if (Array.isArray(value)) {
        queue[entryId] = value as JournalLiveBubbleInput[];
      }
    }
    return queue;
  } catch {
    return {};
  }
}

function writePendingBubbleQueue(
  queue: PendingBubbleQueue,
  storage?: BubbleStorage | null,
): void {
  const store = bubbleStorage(storage);
  if (!store) return;
  try {
    store.setItem(PENDING_BUBBLES_STORAGE_KEY, JSON.stringify(queue));
  } catch {
    // Persistence is best-effort; the retry simply has nothing to replay.
  }
}

/** Append bubbles to the durable queue for `entryId` (merging retries). */
export function enqueuePendingBubbles(
  entryId: string,
  bubbles: JournalLiveBubbleInput[],
  storage?: BubbleStorage | null,
): void {
  if (!entryId || bubbles.length === 0) return;
  const queue = readPendingBubbleQueue(storage);
  queue[entryId] = [...(queue[entryId] ?? []), ...bubbles];
  writePendingBubbleQueue(queue, storage);
}

/**
 * POST the queued bubbles for `entryId`. On success the entry is removed
 * from the queue; on failure it stays queued and the error is logged —
 * never swallowed silently. Returns whether the queue is now empty.
 */
export async function flushPendingLiveBubbles(
  entryId: string,
  post: (entryId: string, bubbles: JournalLiveBubbleInput[]) => Promise<unknown>,
  storage?: BubbleStorage | null,
): Promise<boolean> {
  const queue = readPendingBubbleQueue(storage);
  const bubbles = queue[entryId];
  if (!bubbles || bubbles.length === 0) return true;
  try {
    await post(entryId, bubbles);
  } catch (err) {
    console.error(
      `journal: failed to POST live bubbles for entry ${entryId}; left queued for retry`,
      err,
    );
    return false;
  }
  delete queue[entryId];
  writePendingBubbleQueue(queue, storage);
  return true;
}

/**
 * Remove any queued bubbles for `entryId` without POSTing them. Used by the
 * discard path: a discarded take must never POST bubbles, so its queue entry
 * is dropped entirely.
 */
export function clearPendingBubbles(
  entryId: string,
  storage?: BubbleStorage | null,
): void {
  if (!entryId) return;
  const queue = readPendingBubbleQueue(storage);
  if (!(entryId in queue)) return;
  delete queue[entryId];
  writePendingBubbleQueue(queue, storage);
}

/**
 * Flush queued bubbles for every entry in `verifiedEntryIds` (entries now
 * `server_verified` after a sync). Unverified entries stay queued untouched;
 * a failed POST keeps its entry queued and is logged by
 * `flushPendingLiveBubbles`, so a later drain retries it. Returns the entry
 * ids whose queues drained successfully.
 */
export async function drainPendingLiveBubbles(
  verifiedEntryIds: Iterable<string>,
  post: (entryId: string, bubbles: JournalLiveBubbleInput[]) => Promise<unknown>,
  storage?: BubbleStorage | null,
): Promise<string[]> {
  const verified = new Set(verifiedEntryIds);
  const drained: string[] = [];
  for (const entryId of Object.keys(readPendingBubbleQueue(storage))) {
    if (!verified.has(entryId)) continue;
    if (await flushPendingLiveBubbles(entryId, post, storage)) {
      drained.push(entryId);
    }
  }
  return drained;
}
