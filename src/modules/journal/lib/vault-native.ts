/**
 * `NativeJournalVault` — the phone vault behind the merged Task 5
 * `JournalVault` interface (spec §6.2). Every operation delegates to the
 * native segment store (`tauri-plugin-journal`) through
 * `src/lib/native/journal.ts`; the 1 GiB cap is enforced native-side in
 * `seal_segment`, so a dead WebView cannot overflow it, and a refusal
 * surfaces as `JournalVaultFullError`.
 *
 * The types here mirror the merged Task 5 shapes (`JournalVault`,
 * `JournalSessionRecord`, `JournalSegmentMeta`, `SealedSegment`,
 * `CreateJournalSessionMeta`, `JournalSessionPatch`) field-for-field. They
 * are kept self-contained in this file (re-exported from the bridge module)
 * because Task 5's `types.ts` is not in this branch; the controller dedupes
 * the imports at merge time. `vault-facade.ts` selection stays Task 5's.
 */

import {
  loadJournalBridge,
  type CreateJournalSessionMeta,
  type JournalBridge,
  type JournalSegmentMeta,
  type JournalSessionPatch,
  type JournalSessionRecord,
  type NativeJournalSessionRecord,
  type SealedSegment,
} from '@/modules/journal/native/journal';

export type {
  CreateJournalSessionMeta,
  JournalModality,
  JournalSegmentMeta,
  JournalSessionPatch,
  JournalSessionRecord,
  SealedSegment,
  SessionState,
  TranscriptStatus,
} from '@/modules/journal/native/journal';
export { JournalVaultFullError } from '@/modules/journal/native/journal';

/** Phone vault cap (spec §6.2 / §10.2): 1 GiB, enforced native-side. */
export const PHONE_VAULT_CAP_BYTES = 1 * 1024 ** 3;

/**
 * The vault contract shared by the OPFS laptop vault and this native vault
 * (merged Task 5 `JournalVault`, field-for-field).
 */
export interface JournalVault {
  /**
   * Seed a session's metadata + manifest before/without any segment.
   * Idempotent: re-creating an existing session applies the provided seed
   * fields over it and keeps its segments and sync bookkeeping.
   */
  createSession(meta: CreateJournalSessionMeta): Promise<JournalSessionRecord>;
  /** Patch display metadata (prompt/energy/mood/…); null when unknown. */
  updateSession(
    id: string,
    patch: JournalSessionPatch,
  ): Promise<JournalSessionRecord | null>;
  putSegment(sessionId: string, seg: SealedSegment): Promise<JournalSegmentMeta>;
  listSessions(): Promise<JournalSessionRecord[]>;
  getSession(id: string): Promise<JournalSessionRecord | null>;
  getSegmentBlob(sessionId: string, seq: number): Promise<Blob | null>;
  markSynced(sessionId: string, seqs: number[]): Promise<void>;
  clearBackedUp(sessionId: string, seqs: number[]): Promise<void>;
  deleteSession(id: string): Promise<void>;
  listTombstones(): Promise<string[]>;
  totalBytes(): Promise<number>;
}

/**
 * Safe container extension for a recorded mime type. Sealed files are always
 * named `seg-NNN.seg` native-side (mime lives in the DB row); this helper
 * remains for callers that derive a display/export name from a mime type.
 * Anything unexpected degrades to `bin`.
 */
export function extensionForMime(mime: string): string {
  const base = (mime ?? '').split(';')[0].trim().toLowerCase();
  const subtype = base.split('/')[1] ?? '';
  const cleaned = subtype.replace(/[^a-z0-9]/g, '');
  if (!cleaned || cleaned.length > 8) return 'bin';
  if (cleaned === 'mpeg') return 'bin';
  return cleaned;
}

export interface NativeJournalVaultDeps {
  /** Injected bridge (tests); defaults to `loadJournalBridge`. */
  bridge?: JournalBridge;
  /** Injected bridge loader (tests); defaults to `loadJournalBridge`. */
  loadBridge?: () => Promise<JournalBridge>;
}

/** Android vault delegating every operation to the native segment store. */
export class NativeJournalVault implements JournalVault {
  private readonly loadBridge: () => Promise<JournalBridge>;
  private bridgePromise: Promise<JournalBridge> | null = null;

  constructor(deps: NativeJournalVaultDeps = {}) {
    if (deps.bridge) {
      const bridge = deps.bridge;
      this.loadBridge = () => Promise.resolve(bridge);
    } else {
      this.loadBridge = deps.loadBridge ?? loadJournalBridge;
    }
  }

  private bridge(): Promise<JournalBridge> {
    this.bridgePromise ??= this.loadBridge();
    return this.bridgePromise;
  }

  async createSession(meta: CreateJournalSessionMeta): Promise<JournalSessionRecord> {
    return (await this.bridge()).createSession(meta);
  }

  async updateSession(
    id: string,
    patch: JournalSessionPatch,
  ): Promise<JournalSessionRecord | null> {
    return (await this.bridge()).updateSession(id, patch);
  }

  async putSegment(sessionId: string, seg: SealedSegment): Promise<JournalSegmentMeta> {
    const bridge = await this.bridge();
    const bytes = Array.from(new Uint8Array(await seg.blob.arrayBuffer()));
    const sealed = await bridge.sealSegment({
      sessionId,
      seq: seg.meta.seq,
      segmentId: seg.meta.segmentId,
      fileName: `seg-${String(seg.meta.seq).padStart(3, '0')}.seg`,
      mime: seg.meta.mime,
      startedWallIso: seg.meta.startedWallIso,
      durationSec: seg.meta.durationSec,
      bytes,
    });
    return { ...seg.meta, bytes: sealed.bytes };
  }

  async listSessions(): Promise<JournalSessionRecord[]> {
    return (await this.bridge()).listSessions();
  }

  async getSession(id: string): Promise<JournalSessionRecord | null> {
    return (await this.bridge()).getSession(id);
  }

  async getSegmentBlob(sessionId: string, seq: number): Promise<Blob | null> {
    const result = await (await this.bridge()).getSegment(sessionId, seq);
    if (!result) return null;
    return new Blob([Uint8Array.from(result.bytes)], { type: result.mime });
  }

  async markSynced(sessionId: string, seqs: number[]): Promise<void> {
    await (await this.bridge()).markAcked(sessionId, seqs);
  }

  async clearBackedUp(sessionId: string, seqs: number[]): Promise<void> {
    await (await this.bridge()).clearBackedUp(sessionId, seqs);
  }

  async deleteSession(id: string): Promise<void> {
    await (await this.bridge()).deleteSession(id);
  }

  async listTombstones(): Promise<string[]> {
    return (await this.bridge()).listTombstones();
  }

  /**
   * Bytes still holding a device copy: segments not in `clearedSeqs`
   * (dropped segments never appear in a native session record).
   */
  async totalBytes(): Promise<number> {
    const sessions = await this.listSessions();
    let total = 0;
    for (const session of sessions) {
      const cleared = new Set(session.clearedSeqs);
      for (const segment of session.segments) {
        if (!cleared.has(segment.seq)) total += segment.bytes;
      }
    }
    return total;
  }
}

// Native records carry per-segment store extras; keep the alias reachable for
// callers that need the richer shape without widening the vault contract.
export type { NativeJournalSessionRecord };
