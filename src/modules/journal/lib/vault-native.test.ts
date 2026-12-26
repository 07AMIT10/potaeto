import { describe, expect, it, vi } from 'vitest';

import type { JournalBridge } from '@/modules/journal/native/journal';
import { JournalVaultFullError } from '@/modules/journal/native/journal';
import {
  NativeJournalVault,
  PHONE_VAULT_CAP_BYTES,
  extensionForMime,
} from './vault-native';

const RECORD = {
  id: 's1',
  deviceId: 'dev',
  capturedAt: '2026-12-13T21:00:00.000Z',
  tzOffsetMin: 0,
  modality: 'video' as const,
  promptText: null,
  energy1To10: null,
  mood1To5: null,
  durationSec: 30,
  segments: [
    {
      seq: 0,
      segmentId: 'dev:s1:0',
      startedWallIso: '2026-12-13T21:00:00.000Z',
      mime: 'video/webm',
      bytes: 3,
      durationSec: 30,
      sha256: 'h',
      path: 'seg-000.seg',
      state: 'sealed',
      acked: false,
      backupCleared: false,
    },
  ],
  syncedSeqs: [],
  clearedSeqs: [] as number[],
  syncState: 'on_device' as const,
  transcriptStatus: 'pending' as const,
  entryId: 's1',
  backupVerifiedAt: null,
  offloadedAt: null,
};

function fakeBridge(overrides: Partial<JournalBridge> = {}): JournalBridge {
  return {
    configure: vi.fn().mockResolvedValue({ configured: true }),
    createSession: vi.fn().mockResolvedValue(RECORD),
    updateSession: vi.fn().mockResolvedValue(RECORD),
    sealSegment: vi.fn().mockResolvedValue({ sha256: 'h', bytes: 3, path: 'seg-000.seg' }),
    listSessions: vi.fn().mockResolvedValue([]),
    getSession: vi.fn().mockResolvedValue(null),
    getSegment: vi.fn().mockResolvedValue({ bytes: [1, 2, 3], mime: 'video/webm' }),
    listTombstones: vi.fn().mockResolvedValue([]),
    markAcked: vi.fn().mockResolvedValue(undefined),
    clearBackedUp: vi.fn().mockResolvedValue(undefined),
    deleteSession: vi.fn().mockResolvedValue(undefined),
    recover: vi.fn().mockResolvedValue({ adopted: 0, dropped: 0, partial: 0 }),
    exportSession: vi.fn().mockResolvedValue({ path: '/x' }),
    scheduleReminder: vi.fn().mockResolvedValue(undefined),
    cancelReminder: vi.fn().mockResolvedValue(undefined),
    onRecover: vi.fn().mockResolvedValue({ unregister: vi.fn() }),
    ...overrides,
  };
}

const meta = {
  seq: 0,
  segmentId: 'dev:s1:0',
  startedWallIso: '2026-12-13T21:00:00.000Z',
  mime: 'video/webm;codecs=vp9,opus',
  bytes: 3,
  durationSec: 29.5,
};

describe('NativeJournalVault', () => {
  it('exposes the 1 GiB phone cap', () => {
    expect(PHONE_VAULT_CAP_BYTES).toBe(1073741824);
  });

  it('derives a safe file extension from the mime type', () => {
    expect(extensionForMime('video/webm;codecs=vp9,opus')).toBe('webm');
    expect(extensionForMime('video/mp4')).toBe('mp4');
    expect(extensionForMime('')).toBe('bin');
    expect(extensionForMime('video/../../etc')).toBe('bin');
  });

  it('putSegment converts the blob to bytes and returns native-sized meta', async () => {
    const bridge = fakeBridge();
    const vault = new NativeJournalVault({ bridge });

    const result = await vault.putSegment('s1', {
      meta,
      blob: new Blob([new Uint8Array([1, 2, 3])], { type: meta.mime }),
    });

    expect(bridge.sealSegment).toHaveBeenCalledWith({
      sessionId: 's1',
      seq: 0,
      segmentId: 'dev:s1:0',
      fileName: 'seg-000.seg',
      mime: meta.mime,
      startedWallIso: meta.startedWallIso,
      durationSec: 29.5,
      bytes: [1, 2, 3],
    });
    expect(result).toEqual({ ...meta, bytes: 3 });
  });

  it('propagates the native vault-full error untouched', async () => {
    const bridge = fakeBridge({
      sealSegment: vi.fn().mockRejectedValue(new JournalVaultFullError('full', 99)),
    });
    const vault = new NativeJournalVault({ bridge });

    await expect(
      vault.putSegment('s1', { meta, blob: new Blob(['x']) }),
    ).rejects.toBeInstanceOf(JournalVaultFullError);
  });

  it('delegates create/update session to the bridge', async () => {
    const bridge = fakeBridge();
    const vault = new NativeJournalVault({ bridge });

    const created = await vault.createSession({
      id: 's1',
      deviceId: 'dev',
      capturedAt: meta.startedWallIso,
    });
    expect(bridge.createSession).toHaveBeenCalledWith({
      id: 's1',
      deviceId: 'dev',
      capturedAt: meta.startedWallIso,
    });
    expect(created.id).toBe('s1');

    await vault.updateSession('s1', { energy1To10: 8, promptText: null });
    expect(bridge.updateSession).toHaveBeenCalledWith('s1', {
      energy1To10: 8,
      promptText: null,
    });
  });

  it('delegates session operations to the bridge', async () => {
    const bridge = fakeBridge({
      listSessions: vi.fn().mockResolvedValue([RECORD]),
      getSession: vi.fn().mockResolvedValue(RECORD),
      listTombstones: vi.fn().mockResolvedValue(['old1']),
    });
    const vault = new NativeJournalVault({ bridge });

    await expect(vault.listSessions()).resolves.toEqual([RECORD]);
    await expect(vault.getSession('s1')).resolves.toEqual(RECORD);
    await vault.markSynced('s1', [0]);
    expect(bridge.markAcked).toHaveBeenCalledWith('s1', [0]);
    await vault.clearBackedUp('s1', [0]);
    expect(bridge.clearBackedUp).toHaveBeenCalledWith('s1', [0]);
    await vault.deleteSession('s1');
    expect(bridge.deleteSession).toHaveBeenCalledWith('s1');
    await expect(vault.listTombstones()).resolves.toEqual(['old1']);
  });

  it('getSegmentBlob builds a typed Blob from native bytes', async () => {
    const bridge = fakeBridge();
    const vault = new NativeJournalVault({ bridge });

    const blob = await vault.getSegmentBlob('s1', 0);
    expect(bridge.getSegment).toHaveBeenCalledWith('s1', 0);
    expect(blob).not.toBeNull();
    expect(blob!.type).toBe('video/webm');
    expect([...new Uint8Array(await blob!.arrayBuffer())]).toEqual([1, 2, 3]);
  });

  it('getSegmentBlob returns null when the segment is gone', async () => {
    const bridge = fakeBridge({ getSegment: vi.fn().mockResolvedValue(null) });
    const vault = new NativeJournalVault({ bridge });
    await expect(vault.getSegmentBlob('s1', 0)).resolves.toBeNull();
  });

  it('totalBytes sums only segments not in clearedSeqs', async () => {
    const bridge = fakeBridge({
      listSessions: vi.fn().mockResolvedValue([
        {
          ...RECORD,
          clearedSeqs: [1],
          segments: [
            { ...RECORD.segments[0], seq: 0, bytes: 10 },
            { ...RECORD.segments[0], seq: 1, bytes: 20 },
          ],
        },
      ]),
    });
    const vault = new NativeJournalVault({ bridge });
    await expect(vault.totalBytes()).resolves.toBe(10);
  });
});
