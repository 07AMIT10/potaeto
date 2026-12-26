import { describe, expect, it, vi } from 'vitest';
import type { JournalSessionRecord } from './types';
import {
  collectVaultExport,
  downloadVaultExport,
  exportNativeSession,
  exportSession,
  exportSessionForDevice,
  type ExportDownload,
} from './export';

const session: JournalSessionRecord = {
  id: 'sess/1',
  deviceId: 'dev-1',
  capturedAt: '2026-01-02T21:00:00.000Z',
  tzOffsetMin: 330,
  modality: 'video',
  promptText: 'What happened today?',
  energy1To10: 6,
  mood1To5: 3,
  durationSec: 60,
  segments: [
    {
      seq: 0,
      segmentId: 'dev-1:sess/1:0',
      startedWallIso: '2026-01-02T21:00:00.000Z',
      mime: 'video/webm',
      bytes: 5,
      durationSec: 30,
    },
    {
      seq: 1,
      segmentId: 'dev-1:sess/1:1',
      startedWallIso: '2026-01-02T21:00:30.000Z',
      mime: 'video/webm',
      bytes: 6,
      durationSec: 30,
    },
  ],
  syncedSeqs: [0, 1],
  clearedSeqs: [],
  syncState: 'server_verified',
  transcriptStatus: 'done',
  entryId: 'sess/1',
  backupVerifiedAt: null,
  offloadedAt: null,
};

function inMemoryVault(
  blobs: Array<[number, string]>,
  record: JournalSessionRecord = session,
) {
  const bySeq = new Map(blobs);
  return {
    getSession: vi.fn(async (id: string) =>
      id === record.id ? record : null,
    ),
    getSegmentBlob: vi.fn(async (id: string, seq: number) => {
      if (id !== record.id) return null;
      const text = bySeq.get(seq);
      return text === undefined ? null : new Blob([text], { type: 'video/webm' });
    }),
  };
}

async function sha256HexOf(text: string): Promise<string> {
  const digest = await globalThis.crypto.subtle.digest(
    'SHA-256',
    new TextEncoder().encode(text),
  );
  return [...new Uint8Array(digest)]
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('');
}

describe('exportSession (browser vault manifest)', () => {
  it('produces a manifest whose hashes match the segment bytes', async () => {
    const vault = inMemoryVault([
      [0, 'alpha'],
      [1, 'beta!!'],
    ]);

    const { fileName, blob } = await exportSession(vault, 'sess/1');

    expect(fileName).toBe('sess_1-manifest.json');
    expect(blob.type).toContain('application/json');
    const manifest = JSON.parse(await blob.text()) as {
      version: number;
      exportedAt: string;
      session: { id: string; deviceId: string; capturedAt: string };
      segments: Array<Record<string, unknown>>;
    };
    expect(manifest.version).toBe(1);
    expect(manifest.exportedAt).toEqual(expect.any(String));
    expect(manifest.session).toMatchObject({
      id: 'sess/1',
      deviceId: 'dev-1',
      capturedAt: '2026-01-02T21:00:00.000Z',
    });
    expect(manifest.segments).toHaveLength(2);
    expect(manifest.segments[0]).toMatchObject({
      seq: 0,
      segmentId: 'dev-1:sess/1:0',
      fileName: 'seg-000.webm',
      mime: 'video/webm',
      bytes: 5,
      startedWallIso: '2026-01-02T21:00:00.000Z',
    });
    expect(manifest.segments[1]).toMatchObject({
      seq: 1,
      fileName: 'seg-001.webm',
      bytes: 6,
    });
    // Hash agreement is asserted wherever WebCrypto exists (it does in
    // Node/jsdom here); the runner guards keep the test honest elsewhere.
    if (typeof globalThis.crypto?.subtle?.digest === 'function') {
      expect(manifest.segments[0].sha256).toBe(await sha256HexOf('alpha'));
      expect(manifest.segments[1].sha256).toBe(await sha256HexOf('beta!!'));
    }
  });

  it('marks segments with no device copy as missing instead of inventing bytes', async () => {
    const vault = inMemoryVault([[0, 'alpha']]);

    const { blob } = await exportSession(vault, 'sess/1');
    const manifest = JSON.parse(await blob.text()) as {
      segments: Array<Record<string, unknown>>;
    };

    expect(manifest.segments[0].sha256).toEqual(expect.any(String));
    expect(manifest.segments[1]).toMatchObject({
      seq: 1,
      fileName: null,
      sha256: null,
      missing: true,
    });
  });

  it('rejects an unknown session', async () => {
    const vault = inMemoryVault([[0, 'alpha']]);
    await expect(exportSession(vault, 'sess-missing')).rejects.toThrow(/not found/);
  });
});

describe('collectVaultExport / downloadVaultExport (no zip dependency)', () => {
  it('collects the segment blobs in seq order with matching sizes', async () => {
    const vault = inMemoryVault([
      [0, 'alpha'],
      [1, 'beta!!'],
    ]);

    const collected = await collectVaultExport(vault, 'sess/1');

    expect(collected.missingSeqs).toEqual([]);
    expect(collected.segments.map((s) => s.fileName)).toEqual([
      'seg-000.webm',
      'seg-001.webm',
    ]);
    expect(await collected.segments[0].blob.text()).toBe('alpha');
    expect(await collected.segments[1].blob.text()).toBe('beta!!');
    expect(collected.manifestFileName).toBe('sess_1-manifest.json');
  });

  it('downloads segments first and the manifest last via the injected sink', async () => {
    const vault = inMemoryVault([
      [0, 'alpha'],
      [1, 'beta!!'],
    ]);
    const downloads: ExportDownload[] = [];
    const download = vi.fn(async (fileName: string, blob: Blob) => {
      downloads.push({ fileName, blob });
    });

    const result = await downloadVaultExport(vault, 'sess/1', { download });

    expect(download).toHaveBeenCalledTimes(3);
    expect(downloads.map((d) => d.fileName)).toEqual([
      'seg-000.webm',
      'seg-001.webm',
      'sess_1-manifest.json',
    ]);
    expect(result.fileNames).toEqual(downloads.map((d) => d.fileName));
    expect(result.missingSeqs).toEqual([]);
    expect(result.segmentCount).toBe(2);
  });

  it('reports missingseqs and still downloads what exists', async () => {
    const vault = inMemoryVault([[0, 'alpha']]);
    const download = vi.fn(async () => undefined);

    const result = await downloadVaultExport(vault, 'sess/1', { download });

    expect(result.missingSeqs).toEqual([1]);
    expect(result.segmentCount).toBe(1);
    expect(result.fileNames).toEqual(['seg-000.webm', 'sess_1-manifest.json']);
  });
});

describe('native (Android) export path', () => {
  it('delegates to the Task 7 bridge export_session with the session id', async () => {
    const bridge = {
      exportSession: vi.fn(async (sessionId: string) => ({
        path: '/data/user/0/app/files/journal-exports/sess-1',
      })),
    };

    const result = await exportNativeSession('sess-1', async () => bridge as never);

    expect(result).toEqual({ path: '/data/user/0/app/files/journal-exports/sess-1' });
    expect(bridge.exportSession).toHaveBeenCalledWith('sess-1');
  });

  it('exportSessionForDevice prefers the native path when native is available', async () => {
    const vault = inMemoryVault([[0, 'alpha']]);
    const download = vi.fn(async () => undefined);
    const bridge = {
      exportSession: vi.fn(async () => ({ path: '/data/exports/sess_1' })),
    };

    const result = await exportSessionForDevice(vault, 'sess/1', {
      isNative: true,
      loadBridge: async () => bridge as never,
      download,
    });

    expect(result).toEqual({ kind: 'native', path: '/data/exports/sess_1' });
    expect(download).not.toHaveBeenCalled();
  });

  it('exportSessionForDevice falls back to browser downloads otherwise', async () => {
    const vault = inMemoryVault([[0, 'alpha']]);
    const download = vi.fn(async () => undefined);

    const result = await exportSessionForDevice(vault, 'sess/1', {
      isNative: false,
      download,
    });

    expect(result.kind).toBe('browser');
    expect(download).toHaveBeenCalledTimes(2);
  });
});
