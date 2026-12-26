import { describe, expect, it } from 'vitest';
import {
  LAPTOP_VAULT_CAP_BYTES,
  OpfsJournalVault,
  VaultFullError,
  type OpfsDirectoryHandleLike,
  type OpfsFileHandleLike,
} from './vault';
import type { SealedSegment } from './types';

/**
 * In-memory OPFS shim: jsdom has no Origin Private File System and the
 * existing storage doubles only stub `navigator.storage.getDirectory`, so
 * the vault is exercised against this structural test double. Production
 * code resolves the real OPFS root via `navigator.storage.getDirectory()`.
 */
class MemWritable {
  private parts: Blob[] = [];

  constructor(private readonly file: MemFile) {}

  async write(data: Blob | string | ArrayBuffer | Uint8Array): Promise<void> {
    const blob =
      data instanceof Blob
        ? data
        : new Blob([data as BlobPart], { type: '' });
    this.parts.push(blob);
  }

  async close(): Promise<void> {
    this.file.content = new Blob(this.parts, { type: this.file.content?.type ?? '' });
    this.file.lastModified = Date.now();
  }
}

class MemFile {
  content: Blob = new Blob([], { type: '' });
  lastModified = Date.parse('2026-01-01T21:00:00.000Z');

  constructor(readonly name: string) {}
}

class MemFileHandle implements OpfsFileHandleLike {
  readonly kind = 'file' as const;

  constructor(readonly file: MemFile) {}

  get name(): string {
    return this.file.name;
  }

  async getFile(): Promise<File> {
    return new File([this.file.content], this.file.name, {
      type: this.file.content.type,
      lastModified: this.file.lastModified,
    });
  }

  async createWritable(): Promise<MemWritable> {
    return new MemWritable(this.file);
  }
}

class MemDirHandle implements OpfsDirectoryHandleLike {
  readonly kind = 'directory' as const;
  readonly dirs = new Map<string, MemDirHandle>();
  readonly files = new Map<string, MemFile>();

  constructor(readonly name: string) {}

  async getDirectoryHandle(
    name: string,
    opts?: { create?: boolean },
  ): Promise<MemDirHandle> {
    let dir = this.dirs.get(name);
    if (!dir) {
      if (!opts?.create) throw new Error(`no such directory ${name}`);
      dir = new MemDirHandle(name);
      this.dirs.set(name, dir);
    }
    return dir;
  }

  async getFileHandle(
    name: string,
    opts?: { create?: boolean },
  ): Promise<MemFileHandle> {
    let file = this.files.get(name);
    if (!file) {
      if (!opts?.create) throw new Error(`no such file ${name}`);
      file = new MemFile(name);
      this.files.set(name, file);
    }
    return new MemFileHandle(file);
  }

  async removeEntry(name: string, opts?: { recursive?: boolean }): Promise<void> {
    if (this.dirs.delete(name) || this.files.delete(name)) return;
    if (!opts?.recursive) throw new Error(`no such entry ${name}`);
    throw new Error(`no such entry ${name}`);
  }

  async *values(): AsyncIterable<MemDirHandle | MemFileHandle> {
    for (const dir of this.dirs.values()) yield dir;
    for (const file of this.files.values()) yield new MemFileHandle(file);
  }
}

function memRoot(): MemDirHandle {
  return new MemDirHandle('journal');
}

function vaultFor(root: MemDirHandle, capBytes?: number): OpfsJournalVault {
  return new OpfsJournalVault({
    getRootDirectory: async () => root,
    ...(capBytes !== undefined ? { capBytes } : {}),
    requestPersistence: false,
  });
}

function segment(
  sessionId: string,
  seq: number,
  text: string,
  deviceId = 'dev-1',
  durationSec?: number,
): SealedSegment {
  const blob = new Blob([text], { type: 'video/webm' });
  return {
    meta: {
      seq,
      segmentId: `${deviceId}:${sessionId}:${seq}`,
      startedWallIso: `2026-01-01T21:0${seq}:00.000Z`,
      mime: 'video/webm',
      bytes: blob.size,
      ...(durationSec !== undefined ? { durationSec } : {}),
    },
    blob,
  };
}

describe('OpfsJournalVault', () => {
  it('exports the 15 GiB laptop cap', () => {
    expect(LAPTOP_VAULT_CAP_BYTES).toBe(15 * 1024 ** 3);
  });

  it('round-trips put/list/get across vault instances on the same root', async () => {
    const root = memRoot();
    const vault = vaultFor(root);

    const meta0 = await vault.putSegment('sess-1', segment('sess-1', 0, 'hello'));
    expect(meta0).toEqual({
      seq: 0,
      segmentId: 'dev-1:sess-1:0',
      startedWallIso: '2026-01-01T21:00:00.000Z',
      mime: 'video/webm',
      bytes: 5,
    });
    await vault.putSegment('sess-1', segment('sess-1', 1, 'world!'));

    const reopened = vaultFor(root);
    const sessions = await reopened.listSessions();
    expect(sessions).toHaveLength(1);
    expect(sessions[0]).toMatchObject({
      id: 'sess-1',
      deviceId: 'dev-1',
      entryId: 'sess-1',
      syncState: 'on_device',
      transcriptStatus: 'pending',
    });
    expect(sessions[0].segments.map((s) => s.seq)).toEqual([0, 1]);

    expect(await reopened.getSession('sess-1')).toMatchObject({ id: 'sess-1' });
    expect(await reopened.getSession('missing')).toBeNull();
    await expect((await reopened.getSegmentBlob('sess-1', 0))?.text()).resolves.toBe('hello');
    expect(await reopened.totalBytes()).toBe(11);

    // Re-putting the same seq replaces bytes instead of double-counting.
    await reopened.putSegment('sess-1', segment('sess-1', 0, 'hi'));
    expect(await reopened.totalBytes()).toBe(8);
  });

  it('createSession seeds metadata up front and updateSession patches it back', async () => {
    const root = memRoot();
    const vault = vaultFor(root);

    const created = await vault.createSession({
      id: 'sess-1',
      deviceId: 'dev-9',
      capturedAt: '2026-01-01T21:00:00.000Z',
      tzOffsetMin: 330,
      modality: 'video',
      promptText: 'What happened today?',
      syncState: 'recording',
    });
    expect(created).toMatchObject({
      id: 'sess-1',
      deviceId: 'dev-9',
      capturedAt: '2026-01-01T21:00:00.000Z',
      tzOffsetMin: 330,
      promptText: 'What happened today?',
      energy1To10: null,
      mood1To5: null,
      syncState: 'recording',
      segments: [],
    });
    // Seeded manifest persists before any segment exists.
    expect(await vaultFor(root).getSession('sess-1')).toMatchObject({
      deviceId: 'dev-9',
      promptText: 'What happened today?',
    });

    const patched = await vault.updateSession('sess-1', {
      energy1To10: 7,
      mood1To5: 4,
    });
    expect(patched).toMatchObject({ energy1To10: 7, mood1To5: 4 });
    expect(await vaultFor(root).getSession('sess-1')).toMatchObject({
      energy1To10: 7,
      mood1To5: 4,
      promptText: 'What happened today?',
    });

    // Re-creating an existing session is idempotent and keeps its segments.
    await vault.putSegment('sess-1', segment('sess-1', 0, 'aaa', 'dev-9'));
    const again = await vault.createSession({
      id: 'sess-1',
      deviceId: 'dev-9',
      capturedAt: '2026-01-01T21:00:00.000Z',
    });
    expect(again.segments.map((s) => s.seq)).toEqual([0]);
    expect(again.energy1To10).toBe(7);

    expect(await vault.updateSession('missing', { energy1To10: 1 })).toBeNull();
  });

  it('maintains durationSec from sealed segment extents', async () => {
    const vault = vaultFor(memRoot());

    await vault.createSession({
      id: 'sess-1',
      deviceId: 'dev-1',
      capturedAt: '2026-01-01T21:00:00.000Z',
    });
    expect((await vault.getSession('sess-1'))?.durationSec).toBe(0);

    // Recorder-stamped real durations: a full 30 s segment + a 12.5 s tail.
    await vault.putSegment('sess-1', segment('sess-1', 0, 'aaa', 'dev-1', 30));
    await vault.putSegment('sess-1', segment('sess-1', 1, 'bb', 'dev-1', 12.5));

    const record = await vault.getSession('sess-1');
    expect(record?.durationSec).toBe(42.5);
    expect(record?.syncState).toBe('on_device');
  });

  it('adopts orphan segment files with no manifest at all into a listed session', async () => {
    const root = memRoot();
    const vault = vaultFor(root);

    // Files only: no manifest.json was ever written for this session.
    const dir = await root.getDirectoryHandle('sess-orphan', { create: true });
    for (const [seq, text] of [
      [0, 'aaa'],
      [1, 'bbbb'],
    ] as const) {
      const handle = await dir.getFileHandle(`seg-00${seq}.seg`, { create: true });
      const writable = await handle.createWritable();
      await writable.write(new Blob([text], { type: 'video/webm' }));
      await writable.close();
    }

    const sessions = await vaultFor(root).listSessions();
    expect(sessions).toHaveLength(1);
    expect(sessions[0]).toMatchObject({
      id: 'sess-orphan',
      entryId: 'sess-orphan',
      syncState: 'on_device',
    });
    expect(sessions[0].segments.map((s) => s.seq)).toEqual([0, 1]);
    expect(sessions[0].segments.map((s) => s.bytes)).toEqual([3, 4]);
    expect(sessions[0].durationSec).toBeGreaterThan(0);
    expect(await vault.totalBytes()).toBe(7);
    await expect((await vault.getSegmentBlob('sess-orphan', 1))?.text()).resolves.toBe(
      'bbbb',
    );

    // The synthesized manifest persists: a fresh vault still lists it.
    expect(await vaultFor(root).getSession('sess-orphan')).toMatchObject({
      id: 'sess-orphan',
    });
  });

  it('throws VaultFullError at the cap and never evicts a stored segment', async () => {
    const root = memRoot();
    const vault = vaultFor(root, 10);

    await vault.putSegment('sess-1', segment('sess-1', 0, '123456'));

    const failure = await vault
      .putSegment('sess-1', segment('sess-1', 1, '123456'))
      .catch((err: unknown) => err);
    expect(failure).toBeInstanceOf(VaultFullError);
    expect(failure).toMatchObject({ currentBytes: 6 });

    // The stored segment is untouched: no silent eviction to make room.
    expect(await vault.totalBytes()).toBe(6);
    await expect((await vault.getSegmentBlob('sess-1', 0))?.text()).resolves.toBe('123456');
    expect((await vault.getSession('sess-1'))?.segments.map((s) => s.seq)).toEqual([0]);
  });

  it('markSynced advances state; clearBackedUp deletes files but keeps the manifest row', async () => {
    const vault = vaultFor(memRoot());
    await vault.putSegment('sess-1', segment('sess-1', 0, 'aaa'));
    await vault.putSegment('sess-1', segment('sess-1', 1, 'bbbb'));

    await vault.markSynced('sess-1', [0]);
    let record = await vault.getSession('sess-1');
    expect(record?.syncedSeqs).toEqual([0]);
    expect(record?.syncState).toBe('on_device');

    await vault.markSynced('sess-1', [1]);
    record = await vault.getSession('sess-1');
    expect(record?.syncedSeqs).toEqual([0, 1]);
    expect(record?.syncState).toBe('server_verified');

    await vault.clearBackedUp('sess-1', [0]);
    record = await vault.getSession('sess-1');
    expect(record?.clearedSeqs).toEqual([0]);
    expect(record?.segments.map((s) => s.seq)).toEqual([0, 1]);
    expect(await vault.getSegmentBlob('sess-1', 0)).toBeNull();
    await expect((await vault.getSegmentBlob('sess-1', 1))?.text()).resolves.toBe('bbbb');
    expect(await vault.totalBytes()).toBe(4);
  });

  it('deleteSession removes the session and records a tombstone exactly once', async () => {
    const vault = vaultFor(memRoot());
    await vault.putSegment('sess-1', segment('sess-1', 0, 'aaa'));

    await vault.deleteSession('sess-1');
    expect(await vault.getSession('sess-1')).toBeNull();
    expect(await vault.listSessions()).toEqual([]);
    expect(await vault.listTombstones()).toEqual(['sess-1']);

    await vault.deleteSession('sess-1');
    expect(await vault.listTombstones()).toEqual(['sess-1']);

    // A tombstoned session refuses new segments.
    await expect(
      vault.putSegment('sess-1', segment('sess-1', 0, 'aaa')),
    ).rejects.toThrow(/tombstone/i);
  });

  it('adopts a sealed segment file that crashed before its manifest row', async () => {
    const root = memRoot();
    const vault = vaultFor(root);
    await vault.putSegment('sess-1', segment('sess-1', 0, 'aaa'));

    // Simulate crash-after-file-before-manifest: write seg-001.seg directly.
    const dir = await root.getDirectoryHandle('sess-1');
    const handle = await dir.getFileHandle('seg-001.seg', { create: true });
    const writable = await handle.createWritable();
    await writable.write(new Blob(['orphan'], { type: 'video/webm' }));
    await writable.close();

    const sessions = await vaultFor(root).listSessions();
    expect(sessions[0].segments.map((s) => s.seq)).toEqual([0, 1]);
    const adopted = sessions[0].segments.find((s) => s.seq === 1);
    expect(adopted).toMatchObject({
      segmentId: 'dev-1:sess-1:1',
      bytes: 6,
    });
    await expect((await vault.getSegmentBlob('sess-1', 1))?.text()).resolves.toBe('orphan');
  });
});
