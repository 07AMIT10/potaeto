/**
 * Laptop OPFS journal vault.
 *
 * Layout under the origin-private root's `journal/` directory:
 *   <sessionId>/manifest.json   (session record incl. synced/cleared seqs)
 *   <sessionId>/seg-NNN.seg     (one sealed segment file per seq)
 *   tombstones.json             (locally deleted session ids, forever)
 *
 * Segments are written to their file first, then the manifest is rewritten
 * (tmp + `move()` rename where the browser allows it, else a full rewrite).
 * A crash between the two leaves a sealed file with no manifest row; the
 * next read adopts it into the manifest (spec §6.1). A crash before any
 * manifest was written (`createSession` seeds one up front, so this needs
 * a segment write with no prior seed) leaves only segment files; the next
 * read synthesizes a session record + manifest from those files alone —
 * device id and capture instant are then best-effort from the files. At
 * the cap, `putSegment` throws `VaultFullError` — un-backed-up segments
 * are never evicted to make room.
 *
 * The SQLite OPFS worker (`src/lib/storage/opfs-worker.ts`) serves the
 * SAH-Pool SQLite client only; segment files use the main-thread async
 * OPFS handle APIs against the same private origin storage.
 */

import { requestStoragePersistence } from '@/lib/storage/persistence';
import type {
  CreateJournalSessionMeta,
  JournalSegmentMeta,
  JournalSessionPatch,
  JournalSessionRecord,
  SealedSegment,
} from './types';

/** Laptop vault cap (user decision §10.2): 15 GiB. */
export const LAPTOP_VAULT_CAP_BYTES = 15 * 1024 ** 3;

/** Thrown by `putSegment` at the cap; carries the bytes currently held. */
export class VaultFullError extends Error {
  readonly currentBytes: number;
  readonly capBytes: number;

  constructor(currentBytes: number, capBytes: number = LAPTOP_VAULT_CAP_BYTES) {
    super(
      `Journal vault full: ${currentBytes} bytes held (cap ${capBytes}); ` +
        'refusing to evict un-backed-up segments',
    );
    this.name = 'VaultFullError';
    this.currentBytes = currentBytes;
    this.capBytes = capBytes;
  }
}

/**
 * The vault contract shared by the OPFS laptop vault and the Android
 * native vault (Task 7). `getSegmentBlob`/`listTombstones` complete the
 * brief's method list with the reads the uploader flow requires.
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

/** Structural OPFS writable stream (subset of `FileSystemWritableFileStream`). */
export interface OpfsWritableLike {
  write(data: Blob | string | ArrayBuffer | Uint8Array): Promise<void>;
  close(): Promise<void>;
}

/** Structural OPFS file handle (subset of `FileSystemFileHandle`). */
export interface OpfsFileHandleLike {
  kind: 'file';
  name: string;
  getFile(): Promise<File>;
  createWritable(): Promise<OpfsWritableLike>;
}

/** Structural OPFS directory handle (subset of `FileSystemDirectoryHandle`). */
export interface OpfsDirectoryHandleLike {
  kind: 'directory';
  name: string;
  getDirectoryHandle(
    name: string,
    opts?: { create?: boolean },
  ): Promise<OpfsDirectoryHandleLike>;
  getFileHandle(
    name: string,
    opts?: { create?: boolean },
  ): Promise<OpfsFileHandleLike>;
  removeEntry(name: string, opts?: { recursive?: boolean }): Promise<void>;
  values(): AsyncIterable<OpfsDirectoryHandleLike | OpfsFileHandleLike>;
}

export interface OpfsJournalVaultOptions {
  capBytes?: number;
  /** Resolves the `journal/` vault root directory; defaults to real OPFS. */
  getRootDirectory?: () => Promise<OpfsDirectoryHandleLike>;
  /** Request `navigator.storage.persist()` on first save (default true). */
  requestPersistence?: boolean;
}

const MANIFEST_NAME = 'manifest.json';
const MANIFEST_TMP_NAME = 'manifest.json.tmp';
const TOMBSTONES_NAME = 'tombstones.json';

interface VaultManifest {
  version: 1;
  session: JournalSessionRecord;
}

function segmentFileName(seq: number): string {
  return `seg-${String(seq).padStart(3, '0')}.seg`;
}

function parseSegmentSeq(name: string): number | null {
  const match = /^seg-(\d+)\.seg$/.exec(name);
  return match ? Number(match[1]) : null;
}

function sessionDirName(sessionId: string): string {
  return sessionId.replace(/[^A-Za-z0-9._-]/g, '_');
}

function deviceIdFromSegmentId(segmentId: string): string {
  const head = segmentId.split(':', 1)[0];
  return head && head !== segmentId ? head : 'unknown-device';
}

/** Nominal sealed-segment length; only a fallback (see deriveDurationSec). */
const NOMINAL_SEGMENT_SEC = 30;
/** Start gaps beyond this are not segment extents (pause/crash/adoption). */
const MAX_PLAUSIBLE_GAP_SEC = 300;

/**
 * Session duration from sealed segment extents. Recorder-sealed segments
 * carry their real `durationSec`, which is summed exactly. Segments
 * without one (adopted/legacy) contribute their start-to-next-start gap
 * when plausible; the last such segment contributes the previous
 * segment's implied length, and a lone untimed segment the nominal 30 s.
 */
function deriveDurationSec(segments: JournalSegmentMeta[]): number {
  if (segments.length === 0) return 0;
  const sorted = [...segments].sort((a, b) => a.seq - b.seq);
  const starts = sorted.map((s) => Date.parse(s.startedWallIso) / 1000);
  let total = 0;
  let prevImplied = NOMINAL_SEGMENT_SEC;
  sorted.forEach((seg, i) => {
    let implied: number;
    const own = seg.durationSec;
    if (typeof own === 'number' && Number.isFinite(own) && own >= 0) {
      implied = own;
    } else {
      const gapNext =
        i + 1 < sorted.length &&
        Number.isFinite(starts[i]) &&
        Number.isFinite(starts[i + 1])
          ? starts[i + 1] - starts[i]
          : Number.NaN;
      if (Number.isFinite(gapNext) && gapNext > 0 && gapNext <= MAX_PLAUSIBLE_GAP_SEC) {
        implied = gapNext;
      } else if (i > 0) {
        implied = prevImplied;
      } else {
        implied = NOMINAL_SEGMENT_SEC;
      }
    }
    total += implied;
    prevImplied = implied;
  });
  return total;
}

/** Apply a metadata patch; only defined values overwrite existing ones. */
function applySessionPatch(
  session: JournalSessionRecord,
  patch: JournalSessionPatch,
): void {
  if (patch.deviceId !== undefined) session.deviceId = patch.deviceId;
  if (patch.capturedAt !== undefined) session.capturedAt = patch.capturedAt;
  if (patch.tzOffsetMin !== undefined) session.tzOffsetMin = patch.tzOffsetMin;
  if (patch.modality !== undefined) session.modality = patch.modality;
  if (patch.promptText !== undefined) session.promptText = patch.promptText;
  if (patch.energy1To10 !== undefined) session.energy1To10 = patch.energy1To10;
  if (patch.mood1To5 !== undefined) session.mood1To5 = patch.mood1To5;
  if (patch.durationSec !== undefined) session.durationSec = patch.durationSec;
  if (patch.syncState !== undefined) session.syncState = patch.syncState;
  if (patch.transcriptStatus !== undefined) {
    session.transcriptStatus = patch.transcriptStatus;
  }
  if (patch.entryId !== undefined) session.entryId = patch.entryId;
}

async function defaultRootDirectory(): Promise<OpfsDirectoryHandleLike> {
  const storage = (globalThis.navigator?.storage ?? null) as
    | { getDirectory?: () => Promise<unknown> }
    | null;
  if (typeof storage?.getDirectory !== 'function') {
    throw new Error('OPFS unavailable: navigator.storage.getDirectory is missing');
  }
  const originRoot = (await storage.getDirectory()) as OpfsDirectoryHandleLike;
  return originRoot.getDirectoryHandle('journal', { create: true });
}

async function writeToHandle(
  handle: OpfsFileHandleLike,
  data: Blob | string,
): Promise<void> {
  const writable = await handle.createWritable();
  await writable.write(data);
  await writable.close();
}

async function readHandleText(
  dir: OpfsDirectoryHandleLike,
  name: string,
): Promise<string | null> {
  try {
    const handle = await dir.getFileHandle(name);
    return await (await handle.getFile()).text();
  } catch {
    return null;
  }
}

async function listEntries(
  dir: OpfsDirectoryHandleLike,
): Promise<Array<OpfsDirectoryHandleLike | OpfsFileHandleLike>> {
  const entries: Array<OpfsDirectoryHandleLike | OpfsFileHandleLike> = [];
  for await (const entry of dir.values()) entries.push(entry);
  return entries;
}

export class OpfsJournalVault implements JournalVault {
  private readonly capBytes: number;
  private readonly getRootDirectory: () => Promise<OpfsDirectoryHandleLike>;
  private readonly shouldRequestPersistence: boolean;
  private persistenceRequested = false;

  constructor(opts: OpfsJournalVaultOptions = {}) {
    this.capBytes = opts.capBytes ?? LAPTOP_VAULT_CAP_BYTES;
    this.getRootDirectory = opts.getRootDirectory ?? defaultRootDirectory;
    this.shouldRequestPersistence = opts.requestPersistence ?? true;
  }

  async createSession(
    meta: CreateJournalSessionMeta,
  ): Promise<JournalSessionRecord> {
    if ((await this.listTombstones()).includes(meta.id)) {
      throw new Error(
        `refusing to create tombstoned session ${meta.id}`,
      );
    }
    const root = await this.getRootDirectory();
    const dir = await root.getDirectoryHandle(sessionDirName(meta.id), {
      create: true,
    });
    await this.maybeRequestPersistence();

    const existing = await this.loadSession(dir);
    if (existing) {
      applySessionPatch(existing, {
        deviceId: meta.deviceId,
        capturedAt: meta.capturedAt,
        ...(meta.tzOffsetMin !== undefined ? { tzOffsetMin: meta.tzOffsetMin } : {}),
        ...(meta.modality !== undefined ? { modality: meta.modality } : {}),
        ...(meta.promptText !== undefined ? { promptText: meta.promptText } : {}),
        ...(meta.syncState !== undefined ? { syncState: meta.syncState } : {}),
      });
      await this.writeManifest(dir, existing);
      return existing;
    }

    const session: JournalSessionRecord = {
      id: meta.id,
      deviceId: meta.deviceId,
      capturedAt: meta.capturedAt,
      tzOffsetMin: meta.tzOffsetMin ?? 0,
      modality: meta.modality ?? 'video',
      promptText: meta.promptText ?? null,
      energy1To10: null,
      mood1To5: null,
      durationSec: 0,
      segments: [],
      syncedSeqs: [],
      clearedSeqs: [],
      syncState: meta.syncState ?? 'recording',
      transcriptStatus: 'pending',
      entryId: meta.id,
      backupVerifiedAt: null,
      offloadedAt: null,
    };
    // Seed the manifest now: a crash before the first segment seals still
    // recovers the session (and any orphan files adopt into it).
    await this.writeManifest(dir, session);
    return session;
  }

  async updateSession(
    id: string,
    patch: JournalSessionPatch,
  ): Promise<JournalSessionRecord | null> {
    const root = await this.getRootDirectory();
    let dir: OpfsDirectoryHandleLike;
    try {
      dir = await root.getDirectoryHandle(sessionDirName(id));
    } catch {
      return null;
    }
    const session = await this.loadSession(dir);
    if (!session) return null;
    applySessionPatch(session, patch);
    await this.writeManifest(dir, session);
    return session;
  }

  async putSegment(
    sessionId: string,
    seg: SealedSegment,
  ): Promise<JournalSegmentMeta> {
    if ((await this.listTombstones()).includes(sessionId)) {
      throw new Error(
        `refusing to store segment for tombstoned session ${sessionId}`,
      );
    }

    const root = await this.getRootDirectory();
    const dir = await root.getDirectoryHandle(sessionDirName(sessionId), {
      create: true,
    });
    const existing = await this.readManifest(dir);

    const current = await this.totalBytes();
    const replacedBytes =
      existing?.session.segments.find((m) => m.seq === seg.meta.seq &&
        !existing.session.clearedSeqs.includes(m.seq))?.bytes ?? 0;
    const heldAfterReplace = current - replacedBytes;
    if (heldAfterReplace + seg.blob.size > this.capBytes) {
      throw new VaultFullError(current, this.capBytes);
    }

    await this.maybeRequestPersistence();

    const fileHandle = await dir.getFileHandle(segmentFileName(seg.meta.seq), {
      create: true,
    });
    await writeToHandle(fileHandle, seg.blob);

    // Re-read after the write: totalBytes() above may have adopted orphan
    // segments into the manifest, and merging into that fresher copy keeps
    // their rows instead of overwriting them with the stale snapshot.
    const freshest = await this.readManifest(dir);
    const session = freshest?.session ?? existing?.session ?? this.freshSession(sessionId, seg);
    const metas = new Map(session.segments.map((m) => [m.seq, m]));
    metas.delete(seg.meta.seq);
    metas.set(seg.meta.seq, seg.meta);
    session.segments = [...metas.values()].sort((a, b) => a.seq - b.seq);
    if (session.clearedSeqs.includes(seg.meta.seq)) {
      session.clearedSeqs = session.clearedSeqs.filter((s) => s !== seg.meta.seq);
    }
    // Duration is vault-maintained from sealed extents (recorder-stamped
    // per-segment durations when present), never a seeded default.
    session.durationSec = deriveDurationSec(session.segments);
    if (session.syncState === 'recording') session.syncState = 'on_device';
    await this.writeManifest(dir, session);
    return seg.meta;
  }

  async listSessions(): Promise<JournalSessionRecord[]> {
    const root = await this.getRootDirectory();
    const sessions: JournalSessionRecord[] = [];
    for (const entry of await listEntries(root)) {
      if (entry.kind !== 'directory') continue;
      const session = await this.loadSession(entry as OpfsDirectoryHandleLike);
      if (session) sessions.push(session);
    }
    sessions.sort((a, b) => b.capturedAt.localeCompare(a.capturedAt) || a.id.localeCompare(b.id));
    return sessions;
  }

  async getSession(id: string): Promise<JournalSessionRecord | null> {
    const root = await this.getRootDirectory();
    try {
      const dir = await root.getDirectoryHandle(sessionDirName(id));
      return this.loadSession(dir);
    } catch {
      return null;
    }
  }

  async getSegmentBlob(sessionId: string, seq: number): Promise<Blob | null> {
    const root = await this.getRootDirectory();
    try {
      const dir = await root.getDirectoryHandle(sessionDirName(sessionId));
      const handle = await dir.getFileHandle(segmentFileName(seq));
      return await handle.getFile();
    } catch {
      return null;
    }
  }

  async markSynced(sessionId: string, seqs: number[]): Promise<void> {
    await this.mutateSession(sessionId, (session) => {
      const known = new Set(session.segments.map((m) => m.seq));
      session.syncedSeqs = [
        ...new Set([...session.syncedSeqs, ...seqs.filter((s) => known.has(s))]),
      ].sort((a, b) => a - b);
      const allSynced =
        session.segments.length > 0 &&
        session.segments.every((m) => session.syncedSeqs.includes(m.seq));
      if (allSynced) {
        session.syncState =
          session.syncState === 'offloaded' ? 'offloaded' : 'server_verified';
      } else if (session.syncState === 'server_verified') {
        session.syncState = 'on_device';
      }
    });
  }

  async clearBackedUp(sessionId: string, seqs: number[]): Promise<void> {
    const root = await this.getRootDirectory();
    let dir: OpfsDirectoryHandleLike;
    try {
      dir = await root.getDirectoryHandle(sessionDirName(sessionId));
    } catch {
      return;
    }
    await this.mutateSession(sessionId, (session) => {
      session.clearedSeqs = [...new Set([...session.clearedSeqs, ...seqs])].sort(
        (a, b) => a - b,
      );
    });
    for (const seq of seqs) {
      try {
        await dir.removeEntry(segmentFileName(seq));
      } catch {
        // Already gone (e.g. a repeated clear): the manifest row is the record.
      }
    }
  }

  async deleteSession(id: string): Promise<void> {
    const root = await this.getRootDirectory();
    try {
      await root.removeEntry(sessionDirName(id), { recursive: true });
    } catch {
      // Directory may already be gone; the tombstone below is still recorded.
    }
    const tombstones = await this.listTombstones();
    if (!tombstones.includes(id)) {
      tombstones.push(id);
      const handle = await root.getFileHandle(TOMBSTONES_NAME, { create: true });
      await writeToHandle(handle, JSON.stringify(tombstones));
    }
  }

  async listTombstones(): Promise<string[]> {
    let root: OpfsDirectoryHandleLike;
    try {
      root = await this.getRootDirectory();
    } catch {
      return [];
    }
    const text = await readHandleText(root, TOMBSTONES_NAME);
    if (!text) return [];
    try {
      const parsed: unknown = JSON.parse(text);
      return Array.isArray(parsed)
        ? parsed.filter((v): v is string => typeof v === 'string')
        : [];
    } catch {
      return [];
    }
  }

  async totalBytes(): Promise<number> {
    let total = 0;
    for (const session of await this.listSessions()) {
      for (const seg of session.segments) {
        if (!session.clearedSeqs.includes(seg.seq)) total += seg.bytes;
      }
    }
    return total;
  }

  private freshSession(sessionId: string, seg: SealedSegment): JournalSessionRecord {
    return {
      id: sessionId,
      deviceId: deviceIdFromSegmentId(seg.meta.segmentId),
      capturedAt: seg.meta.startedWallIso,
      tzOffsetMin: 0,
      modality: seg.meta.mime.startsWith('audio') ? 'audio_only' : 'video',
      promptText: null,
      energy1To10: null,
      mood1To5: null,
      durationSec: 0,
      segments: [],
      syncedSeqs: [],
      clearedSeqs: [],
      syncState: 'on_device',
      transcriptStatus: 'pending',
      entryId: sessionId,
      backupVerifiedAt: null,
      offloadedAt: null,
    };
  }

  private async mutateSession(
    sessionId: string,
    mutate: (session: JournalSessionRecord) => void,
  ): Promise<void> {
    const root = await this.getRootDirectory();
    let dir: OpfsDirectoryHandleLike;
    try {
      dir = await root.getDirectoryHandle(sessionDirName(sessionId));
    } catch {
      return;
    }
    const session = await this.loadSession(dir);
    if (!session) return;
    mutate(session);
    await this.writeManifest(dir, session);
  }

  /**
   * Load a session, adopting sealed segment files that have no manifest
   * row yet (crash between file write and manifest rewrite). When no
   * manifest exists at all, synthesize the record from the segment files
   * alone and persist that manifest (device id `unknown-device`, capture
   * instant from the earliest file mtime — both best-effort).
   */
  private async loadSession(
    dir: OpfsDirectoryHandleLike,
  ): Promise<JournalSessionRecord | null> {
    const segmentFiles: Array<{ seq: number; handle: OpfsFileHandleLike }> = [];
    for (const entry of await listEntries(dir)) {
      if (entry.kind !== 'file') continue;
      const seq = parseSegmentSeq(entry.name);
      if (seq !== null) {
        segmentFiles.push({ seq, handle: entry as OpfsFileHandleLike });
      }
    }
    segmentFiles.sort((a, b) => a.seq - b.seq);

    const manifest = await this.readManifest(dir);
    if (!manifest) {
      if (segmentFiles.length === 0) return null;
      return this.synthesizeSession(dir, segmentFiles);
    }

    const session = manifest.session;
    const known = new Set(session.segments.map((m) => m.seq));
    let adopted = false;
    for (const { seq, handle } of segmentFiles) {
      if (known.has(seq)) continue;
      const file = await handle.getFile();
      const mime =
        file.type ||
        (session.modality === 'audio_only' ? 'audio/webm' : 'video/webm');
      session.segments.push({
        seq,
        segmentId: `${session.deviceId}:${session.id}:${seq}`,
        startedWallIso: file.lastModified
          ? new Date(file.lastModified).toISOString()
          : session.capturedAt,
        mime,
        bytes: file.size,
      });
      adopted = true;
    }
    if (adopted) {
      session.segments.sort((a, b) => a.seq - b.seq);
      session.durationSec = deriveDurationSec(session.segments);
      await this.writeManifest(dir, session);
    }
    return session;
  }

  /** Build (and persist) a session record from bare segment files. */
  private async synthesizeSession(
    dir: OpfsDirectoryHandleLike,
    segmentFiles: Array<{ seq: number; handle: OpfsFileHandleLike }>,
  ): Promise<JournalSessionRecord> {
    const files: Array<{ seq: number; file: File }> = [];
    for (const { seq, handle } of segmentFiles) {
      files.push({ seq, file: await handle.getFile() });
    }
    const mtimes = files
      .map((f) => f.file.lastModified)
      .filter((t) => Number.isFinite(t) && t > 0);
    const capturedAt = mtimes.length
      ? new Date(Math.min(...mtimes)).toISOString()
      : new Date(0).toISOString();
    const modality: JournalSessionRecord['modality'] = files.some((f) =>
      f.file.type.startsWith('audio'),
    )
      ? 'audio_only'
      : 'video';
    const segments: JournalSegmentMeta[] = files.map(({ seq, file }) => ({
      seq,
      segmentId: `unknown-device:${dir.name}:${seq}`,
      startedWallIso: file.lastModified
        ? new Date(file.lastModified).toISOString()
        : capturedAt,
      mime: file.type || (modality === 'audio_only' ? 'audio/webm' : 'video/webm'),
      bytes: file.size,
    }));

    const session: JournalSessionRecord = {
      id: dir.name,
      deviceId: 'unknown-device',
      capturedAt,
      tzOffsetMin: 0,
      modality,
      promptText: null,
      energy1To10: null,
      mood1To5: null,
      durationSec: deriveDurationSec(segments),
      segments,
      syncedSeqs: [],
      clearedSeqs: [],
      syncState: 'on_device',
      transcriptStatus: 'pending',
      entryId: dir.name,
      backupVerifiedAt: null,
      offloadedAt: null,
    };
    await this.writeManifest(dir, session);
    return session;
  }

  private async readManifest(
    dir: OpfsDirectoryHandleLike,
  ): Promise<VaultManifest | null> {
    const text = await readHandleText(dir, MANIFEST_NAME);
    if (!text) return null;
    try {
      const parsed = JSON.parse(text) as VaultManifest;
      if (parsed?.version === 1 && parsed.session?.id) return parsed;
      return null;
    } catch {
      return null;
    }
  }

  private async writeManifest(
    dir: OpfsDirectoryHandleLike,
    session: JournalSessionRecord,
  ): Promise<void> {
    const payload = JSON.stringify({ version: 1, session } satisfies VaultManifest);
    const tmp = await dir.getFileHandle(MANIFEST_TMP_NAME, { create: true });
    await writeToHandle(tmp, payload);
    const move = (tmp as OpfsFileHandleLike & { move?: unknown }).move;
    if (typeof move === 'function') {
      try {
        await (move as (name: string) => Promise<void>).call(tmp, MANIFEST_NAME);
        return;
      } catch {
        // Destination exists or rename unsupported: fall through to rewrite.
      }
    }
    const target = await dir.getFileHandle(MANIFEST_NAME, { create: true });
    await writeToHandle(target, payload);
    try {
      await dir.removeEntry(MANIFEST_TMP_NAME);
    } catch {
      // A stale tmp manifest is harmless; the next write overwrites it.
    }
  }

  private async maybeRequestPersistence(): Promise<void> {
    if (!this.shouldRequestPersistence || this.persistenceRequested) return;
    this.persistenceRequested = true;
    try {
      await requestStoragePersistence();
    } catch {
      // Persistence is a hint; the vault cap and sync states stay honest.
    }
  }
}
