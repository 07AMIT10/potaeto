/**
 * Domain types for the Self Journal device-side capture stack.
 *
 * The vault (OPFS on laptop, native store on Android) and the sync uploader
 * share `JournalSessionRecord`; the API client normalizes the server's
 * snake_case wire rows into `JournalServerSession`. Keep this file free of
 * React and fetch so every layer (and Task 7's native vault) can share it.
 */

/** Entry states (spec §6.4): the only honest vocabulary for sync health. */
export type SessionState =
  | 'recording'
  | 'on_device'
  | 'syncing'
  | 'server_verified'
  | 'offloaded';

export type TranscriptStatus = 'pending' | 'done' | 'failed';
export type SummaryStatus = 'pending' | 'done' | 'failed';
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
  /**
   * Actual recorded extent in seconds, stamped by the recorder at seal
   * time (the partial tail is its real length, not a nominal 30 s).
   * Absent for segments adopted from bare files, where the vault derives
   * an approximation from segment start extents instead.
   */
  durationSec?: number;
}

/** A sealed segment handed from the recorder to a vault. */
export interface SealedSegment {
  meta: JournalSegmentMeta;
  blob: Blob;
}

/**
 * The on-device session record both vaults persist. `syncedSeqs` are
 * server-ACKed segments; `clearedSeqs` are segments whose device copy was
 * deleted after backup verification (the manifest row is kept).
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

/**
 * Seed metadata for `JournalVault.createSession`: everything known before
 * the first segment seals. The vault persists it as the session manifest
 * immediately, so a crash mid-first-segment still recovers the session.
 */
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

/**
 * Display/metadata fields a vault accepts after creation (e.g. the Done
 * sheet's energy/mood). Segment-derived `durationSec` is maintained by the
 * vault from sealed extents; an explicit patch is kept until the next
 * segment write re-derives it. Sync bookkeeping (`syncedSeqs`,
 * `clearedSeqs`, segment files) is never patchable here.
 */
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

/** Body for `POST /v1/journal/sessions` (Task 2 frozen contract). */
export interface CreateJournalSessionInput {
  entryId: string;
  deviceId: string;
  sessionId: string;
  capturedAt: string;
  tzOffsetMin: number;
  modality: JournalModality;
  promptText?: string | null;
  energy1To10?: number | null;
  mood1To5?: number | null;
}

/** `HEAD /v1/journal/sessions/{id}/segments/{seq}` result. */
export interface HeadSegmentResult {
  storedBytes: number;
  sha256: string | null;
}

/** ACK for `PUT .../segments/{seq}`; only sent after server hash verify. */
export interface PutSegmentAck {
  segmentId: string;
  seq: number;
  sha256: string;
  storedBytes: number;
  duplicate: boolean;
}

/** Body/answer for `POST .../complete` (sent last, after every segment). */
export interface CompleteSessionInput {
  durationSec: number;
  segmentCount: number;
  manifestSha256: string;
}

export interface CompleteSessionResult {
  /** Server state string (e.g. `server_verified` when complete). */
  state: string;
  missingSeqs: number[];
}

/** One word-level transcript token; clicking it seeks the video. */
export interface JournalTranscriptWord {
  start: number;
  end: number;
  text: string;
}

/** Structured nightly summary as stored server-side (`summary_json`). */
export interface JournalSummaryView {
  text: string | null;
  facts: string[];
  people: string[];
  openLoops: string[];
  verbatimQuote: string | null;
  moodLanguage: string | null;
}

/**
 * One row of `GET /v1/journal/sessions`, normalized to camelCase. The list
 * is also the device-clear signal: `backupVerifiedAt` gates local deletion.
 */
export interface JournalServerSession {
  entryId: string;
  id: string;
  sessionId: string;
  deviceId: string;
  capturedAt: string;
  /** Raw server state string (server vocabulary, e.g. `receiving`). */
  state: string;
  transcriptStatus: TranscriptStatus;
  summaryStatus: SummaryStatus;
  backupVerifiedAt: string | null;
  offloadedAt: string | null;
  durationSec: number;
  segmentCount: number;
  /** Display fields the server row may carry (absent on older rows). */
  promptText?: string | null;
  energy1To10?: number | null;
  mood1To5?: number | null;
  crisisFlag?: boolean;
  deletedAt?: string | null;
  summaryText?: string | null;
  thumbnailUrl?: string | null;
}

/** Per-segment duration on the detail payload (sealed 30s except the last). */
export interface JournalSegmentDuration {
  seq: number;
  durationSec: number;
}

/** Full entry detail (`GET /v1/journal/sessions/{entryId}`) for the detail view. */
export interface JournalEntryDetail extends JournalServerSession {
  crisisFlag: boolean;
  transcriptText: string;
  transcriptWords: JournalTranscriptWord[];
  summary: JournalSummaryView | null;
  /** Absent on older server rows/fixtures; normalize always sets it. */
  segments?: JournalSegmentDuration[];
  /** Server single-source crisis resources text (when crisis_flag). */
  crisisResources?: string | null;
}

export interface JournalSettings {
  reminderTime: string;
  timezone: string;
}

/** Entry-bound signed media ticket from `POST /v1/journal/sessions/{id}/media/ticket`. */
export interface JournalMediaTicket {
  entryId: string;
  token: string;
  /** Absolute ticketed URL for segment 0; reuse `token` for other segments. */
  url: string;
  expiresAt: number;
}

/** One engaged/pinned live-helper Q&A pair persisted with the entry. */
export interface JournalLiveBubbleInput {
  category: string;
  text: string;
  engaged: boolean;
  pinned: boolean;
  shownAt: string;
}
