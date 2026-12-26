/**
 * Per-segment sync uploader for the Self Journal (spec §6.3).
 *
 * For each segment: HEAD-probe (skip when the server already holds the
 * full local size), PUT with `X-Segment-Id`/`X-Sha256`, `markSynced` only
 * on a well-formed ACK, and `POST .../complete` last. Retryable failures
 * back off 1s/2s/4s… capped at 15 min with injected jitter and feed a
 * circuit breaker (3 failures → open 5 min → half-open probe). Non-auth
 * 4xx stop only that session; 401/403 surface a re-pair error. Locally
 * deleted (tombstoned) sessions are checked before every session and
 * never re-upload. Device copies are cleared only when the server list
 * reports `backup_verified_at` — never on mere ACK.
 */

import type {
  CompleteSessionInput,
  CompleteSessionResult,
  CreateJournalSessionInput,
  HeadSegmentResult,
  JournalServerSession,
  PutSegmentAck,
} from './types';
import type { JournalVault } from './vault';

/** Structural server surface the uploader needs (implemented by `JournalApi`). */
export interface JournalUploadApi {
  createSession(input: CreateJournalSessionInput): Promise<unknown>;
  headSegment(entryId: string, seq: number): Promise<HeadSegmentResult>;
  putSegment(
    entryId: string,
    seq: number,
    blob: Blob,
    opts: { segmentId: string; sha256: string },
  ): Promise<PutSegmentAck>;
  completeSession(
    entryId: string,
    input: CompleteSessionInput,
  ): Promise<CompleteSessionResult>;
  listSessions(): Promise<JournalServerSession[]>;
}

/** 401/403: the paired-device credential no longer authenticates. */
export class JournalRePairRequiredError extends Error {
  readonly status: number;

  constructor(status: number) {
    super(
      `server rejected the device credential (${status}): ` +
        're-pair this device to resume journal sync',
    );
    this.name = 'JournalRePairRequiredError';
    this.status = status;
  }
}

export const CIRCUIT_FAILURE_THRESHOLD = 3;
/** Production cooldown (spec §6.3); tests inject a shorter value. */
export const CIRCUIT_COOLDOWN_MS = 5 * 60_000;
export const BACKOFF_BASE_MS = 1_000;
export const BACKOFF_CAP_MS = 15 * 60_000;
/** Tries per segment within one `syncSession` call before giving up. */
export const MAX_SEGMENT_ATTEMPTS = 3;

/**
 * Exponential backoff with jitter: `min(1000 * 2^attempt, 15 min)` plus up
 * to 1 s of injected-random jitter. `attempt` is 0 for the first retry.
 */
export function backoffDelayMs(attempt: number, random: () => number): number {
  const exponential = Math.min(BACKOFF_BASE_MS * 2 ** Math.max(0, attempt), BACKOFF_CAP_MS);
  return exponential + Math.floor(random() * 1000);
}

/** SHA-256 hex digest via `crypto.subtle.digest` over the blob bytes. */
export async function sha256Hex(blob: Blob): Promise<string> {
  const subtle = globalThis.crypto?.subtle;
  if (!subtle) {
    throw new Error('crypto.subtle unavailable: SHA-256 hashing not possible');
  }
  const digest = await subtle.digest('SHA-256', await blob.arrayBuffer());
  return [...new Uint8Array(digest)]
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('');
}

export interface CircuitBreakerOptions {
  threshold?: number;
  cooldownMs?: number;
  now?: () => number;
}

/**
 * Opens after `threshold` consecutive failures for `cooldownMs`; after the
 * cooldown it half-opens (one probe allowed). A probe failure re-opens it;
 * a success resets the failure count.
 */
export class CircuitBreaker {
  failures = 0;
  private readonly threshold: number;
  private readonly cooldownMs: number;
  private readonly now: () => number;
  private openUntilMs: number | null = null;

  constructor(opts: CircuitBreakerOptions = {}) {
    this.threshold = opts.threshold ?? CIRCUIT_FAILURE_THRESHOLD;
    this.cooldownMs = opts.cooldownMs ?? CIRCUIT_COOLDOWN_MS;
    this.now = opts.now ?? (() => Date.now());
  }

  allow(): boolean {
    if (this.openUntilMs === null) return true;
    return this.now() >= this.openUntilMs;
  }

  recordSuccess(): void {
    this.failures = 0;
    this.openUntilMs = null;
  }

  recordFailure(): void {
    this.failures += 1;
    if (this.failures >= this.threshold) {
      this.openUntilMs = this.now() + this.cooldownMs;
    }
  }
}

export interface JournalUploaderDeps {
  vault: JournalVault;
  api: JournalUploadApi;
  hashSha256?: (blob: Blob) => Promise<string>;
  now?: () => number;
  random?: () => number;
  sleep?: (ms: number) => Promise<void>;
  breaker?: CircuitBreaker;
  maxAttemptsPerSegment?: number;
}

export interface SyncSessionResult {
  ackedSeqs: number[];
  complete: boolean;
}

function errorStatus(err: unknown): number | null {
  if (typeof err !== 'object' || err === null) return null;
  const status = (err as { status?: unknown }).status;
  return typeof status === 'number' && Number.isFinite(status) ? status : null;
}

const defaultSleep = (ms: number): Promise<void> =>
  new Promise((resolve) => setTimeout(resolve, ms));

export class JournalUploader {
  readonly breaker: CircuitBreaker;
  private readonly hashSha256: (blob: Blob) => Promise<string>;
  private readonly random: () => number;
  private readonly sleep: (ms: number) => Promise<void>;
  private readonly maxAttempts: number;

  constructor(private readonly deps: JournalUploaderDeps) {
    this.hashSha256 = deps.hashSha256 ?? sha256Hex;
    this.random = deps.random ?? (() => Math.random());
    this.sleep = deps.sleep ?? defaultSleep;
    this.maxAttempts = Math.max(1, deps.maxAttemptsPerSegment ?? MAX_SEGMENT_ATTEMPTS);
    this.breaker =
      deps.breaker ?? new CircuitBreaker({ now: deps.now });
  }

  /**
   * Sync one session. Tombstoned or unknown sessions are no-ops. Non-auth
   * 4xx stops this session quietly; 401/403 throw `JournalRePairRequiredError`;
   * exhausted retryable failures return `complete: false` for a later call.
   */
  async syncSession(id: string): Promise<SyncSessionResult> {
    const { vault, api } = this.deps;

    if ((await vault.listTombstones()).includes(id)) {
      return { ackedSeqs: [], complete: false };
    }
    const record = await vault.getSession(id);
    if (!record || record.segments.length === 0) {
      return { ackedSeqs: [], complete: false };
    }

    const entryId = record.entryId ?? record.id;
    const segments = [...record.segments].sort((a, b) => a.seq - b.seq);
    const ackedSeqs = segments
      .map((s) => s.seq)
      .filter((seq) => record.syncedSeqs.includes(seq));
    const shaBySeq = new Map<number, string>();

    const hasPending = segments.some((s) => !ackedSeqs.includes(s.seq));
    if (hasPending && !this.breaker.allow()) {
      return { ackedSeqs: [...ackedSeqs].sort((a, b) => a - b), complete: false };
    }

    // Short-circuit the re-sync churn for a fully-synced session: when
    // every segment is acked locally and a cheap server probe (the
    // same list membership check `clearIfBackupVerified` uses) shows
    // the entry `server_verified`, skip create/PUTs/complete entirely.
    // Partial sessions resume below; a fully-acked session with no
    // verified server row (e.g. salvaged on-device) still creates.
    const sortedAcked = [...ackedSeqs].sort((a, b) => a - b);
    if (!hasPending && record.entryId) {
      let rows: JournalServerSession[] | null = null;
      try {
        rows = await api.listSessions();
      } catch (err) {
        const status = errorStatus(err);
        if (status === 401 || status === 403) this.classifyFailure(err);
        rows = null;
      }
      const row = rows?.find(
        (r) => r.entryId === entryId || r.id === entryId || r.sessionId === record.id,
      );
      if (row?.state === 'server_verified') {
        await this.clearIfBackupVerified(id, entryId, sortedAcked, rows ?? undefined);
        return { ackedSeqs: sortedAcked, complete: true };
      }
    }

    try {
      await api.createSession({
        entryId,
        deviceId: record.deviceId,
        sessionId: record.id,
        capturedAt: record.capturedAt,
        tzOffsetMin: record.tzOffsetMin,
        modality: record.modality,
        promptText: record.promptText,
        energy1To10: record.energy1To10,
        mood1To5: record.mood1To5,
      });
    } catch (err) {
      this.classifyFailure(err);
      return { ackedSeqs: [...ackedSeqs].sort((a, b) => a - b), complete: false };
    }
    // createSession threw a re-pair error above via classifyFailure; any
    // other failure stops this session without poisoning others.

    for (const seg of segments) {
      if (ackedSeqs.includes(seg.seq)) {
        const blob = await vault.getSegmentBlob(id, seg.seq);
        if (blob) shaBySeq.set(seg.seq, await this.hashSha256(blob));
        continue;
      }

      const blob = await vault.getSegmentBlob(id, seg.seq);
      if (!blob) {
        if (record.clearedSeqs.includes(seg.seq)) {
          ackedSeqs.push(seg.seq);
          continue;
        }
        return { ackedSeqs: [...ackedSeqs].sort((a, b) => a - b), complete: false };
      }
      const sha256 = await this.hashSha256(blob);
      shaBySeq.set(seg.seq, sha256);

      let acked = false;
      for (let attempt = 0; attempt < this.maxAttempts && !acked; attempt += 1) {
        if (!this.breaker.allow()) {
          return { ackedSeqs: [...ackedSeqs].sort((a, b) => a - b), complete: false };
        }
        try {
          const head = await this.headSegmentOrZero(entryId, seg.seq);
          const alreadyStored =
            head.storedBytes === seg.bytes &&
            (head.sha256 === null || head.sha256 === sha256);
          if (alreadyStored) {
            await vault.markSynced(id, [seg.seq]);
            ackedSeqs.push(seg.seq);
            this.breaker.recordSuccess();
            acked = true;
            break;
          }

          const ack = await api.putSegment(entryId, seg.seq, blob, {
            segmentId: seg.segmentId,
            sha256,
          });
          const advances =
            ack.segmentId === seg.segmentId &&
            ack.storedBytes === blob.size &&
            (!ack.sha256 || ack.sha256 === sha256);
          if (!advances) {
            // A 2xx that does not advance the ack is a protocol error:
            // stop this session instead of looping on it.
            this.breaker.recordFailure();
            return { ackedSeqs: [...ackedSeqs].sort((a, b) => a - b), complete: false };
          }
          await vault.markSynced(id, [seg.seq]);
          ackedSeqs.push(seg.seq);
          this.breaker.recordSuccess();
          acked = true;
        } catch (err) {
          const status = errorStatus(err);
          if (status === 401 || status === 403) {
            this.breaker.recordFailure();
            throw new JournalRePairRequiredError(status);
          }
          if (status !== null && status >= 400 && status < 500) {
            // Non-retryable: stop this session; other sessions stay eligible.
            return { ackedSeqs: [...ackedSeqs].sort((a, b) => a - b), complete: false };
          }
          this.breaker.recordFailure();
          if (attempt + 1 >= this.maxAttempts || !this.breaker.allow()) {
            return { ackedSeqs: [...ackedSeqs].sort((a, b) => a - b), complete: false };
          }
          await this.sleep(backoffDelayMs(attempt, this.random));
        }
      }
      if (!acked) {
        return { ackedSeqs: [...ackedSeqs].sort((a, b) => a - b), complete: false };
      }
    }

    const manifestSha256 = await this.hashSha256(
      new Blob(
        [
          JSON.stringify({
            entryId,
            sessionId: record.id,
            segments: segments.map((seg) => ({
              seq: seg.seq,
              segmentId: seg.segmentId,
              bytes: seg.bytes,
              sha256: shaBySeq.get(seg.seq) ?? '',
            })),
          }),
        ],
        { type: 'application/json' },
      ),
    );

    try {
      await api.completeSession(entryId, {
        durationSec: record.durationSec,
        segmentCount: segments.length,
        manifestSha256,
      });
    } catch (err) {
      this.classifyFailure(err);
      return { ackedSeqs: [...ackedSeqs].sort((a, b) => a - b), complete: false };
    }
    this.breaker.recordSuccess();

    const sorted = [...ackedSeqs].sort((a, b) => a - b);
    await this.clearIfBackupVerified(id, entryId, sorted);
    return { ackedSeqs: sorted, complete: true };
  }

  /**
   * Sync every vault session in turn. One session's failure never blocks
   * the others, except a re-pair rejection which surfaces immediately.
   */
  async syncAll(): Promise<void> {
    const sessions = await this.deps.vault.listSessions();
    for (const session of sessions) {
      try {
        await this.syncSession(session.id);
      } catch (err) {
        if (err instanceof JournalRePairRequiredError) throw err;
        // Per-session failures are left for the next sync pass.
      }
    }
  }

  private async headSegmentOrZero(
    entryId: string,
    seq: number,
  ): Promise<HeadSegmentResult> {
    try {
      return await this.deps.api.headSegment(entryId, seq);
    } catch (err) {
      if (errorStatus(err) === 404) return { storedBytes: 0, sha256: null };
      throw err;
    }
  }

  /** Classify a create/complete failure: re-pair throws, retryable feeds the breaker. */
  private classifyFailure(err: unknown): void {
    const status = errorStatus(err);
    if (status === 401 || status === 403) {
      this.breaker.recordFailure();
      throw new JournalRePairRequiredError(status);
    }
    if (status === null || status >= 500) {
      this.breaker.recordFailure();
    }
  }

  /**
   * Clear device copies only once the server list shows the entry
   * backup-verified. Any doubt (row missing, unverified, list failed)
   * retains the local copies.
   */
  private async clearIfBackupVerified(
    sessionId: string,
    entryId: string,
    ackedSeqs: number[],
    knownRows?: JournalServerSession[],
  ): Promise<void> {
    const { vault, api } = this.deps;
    let rows: JournalServerSession[];
    if (knownRows) {
      rows = knownRows;
    } else {
      try {
        rows = await api.listSessions();
      } catch {
        return;
      }
    }
    const row = rows.find(
      (r) => r.entryId === entryId || r.id === entryId || r.sessionId === sessionId,
    );
    if (!row?.backupVerifiedAt) return;

    const fresh = await vault.getSession(sessionId);
    if (!fresh) return;
    const pending = ackedSeqs.filter((seq) => !fresh.clearedSeqs.includes(seq));
    if (pending.length > 0) {
      await vault.clearBackedUp(sessionId, pending);
    }
  }
}
