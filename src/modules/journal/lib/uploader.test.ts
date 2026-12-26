import { afterEach, describe, expect, it, vi } from 'vitest';
import { CoreClient, CoreError } from '@/lib/core/client';
import { JournalApi } from './api';
import type {
  CompleteSessionInput,
  CreateJournalSessionInput,
  HeadSegmentResult,
  JournalServerSession,
  JournalSessionPatch,
  JournalSessionRecord,
  PutSegmentAck,
  SealedSegment,
} from './types';
import type { JournalVault } from './vault';
import {
  CircuitBreaker,
  JournalRePairRequiredError,
  JournalUploader,
  backoffDelayMs,
  sha256Hex,
  type JournalUploadApi,
} from './uploader';

async function fakeHash(blob: Blob): Promise<string> {
  return `hash-${await blob.text()}`;
}

function recordOf(id: string, texts: string[]): JournalSessionRecord {
  return {
    id,
    deviceId: 'dev-1',
    capturedAt: '2026-01-01T21:00:00.000Z',
    tzOffsetMin: 0,
    modality: 'video',
    promptText: null,
    energy1To10: null,
    mood1To5: null,
    durationSec: texts.length * 30,
    segments: texts.map((text, seq) => ({
      seq,
      segmentId: `dev-1:${id}:${seq}`,
      startedWallIso: `2026-01-01T21:0${seq}:00.000Z`,
      mime: 'video/webm',
      bytes: text.length,
    })),
    syncedSeqs: [],
    clearedSeqs: [],
    syncState: 'on_device',
    transcriptStatus: 'pending',
    entryId: id,
    backupVerifiedAt: null,
    offloadedAt: null,
  };
}

class FakeVault implements JournalVault {
  sessions = new Map<string, JournalSessionRecord>();
  blobs = new Map<string, Blob>();
  tombstones: string[] = [];
  clearedCalls: Array<{ sessionId: string; seqs: number[] }> = [];
  syncedCalls: Array<{ sessionId: string; seqs: number[] }> = [];

  add(record: JournalSessionRecord, texts: string[]): void {
    this.sessions.set(record.id, record);
    texts.forEach((text, seq) => {
      this.blobs.set(`${record.id}:${seq}`, new Blob([text], { type: 'video/webm' }));
    });
  }

  async putSegment(sessionId: string, seg: SealedSegment) {
    return seg.meta;
  }

  async createSession(meta: {
    id: string;
    deviceId: string;
    capturedAt: string;
    tzOffsetMin?: number;
    modality?: JournalSessionRecord['modality'];
    promptText?: string | null;
    syncState?: JournalSessionRecord['syncState'];
  }): Promise<JournalSessionRecord> {
    const existing = this.sessions.get(meta.id);
    if (existing) return existing;
    const record: JournalSessionRecord = {
      ...recordOf(meta.id, []),
      deviceId: meta.deviceId,
      capturedAt: meta.capturedAt,
      tzOffsetMin: meta.tzOffsetMin ?? 0,
      modality: meta.modality ?? 'video',
      promptText: meta.promptText ?? null,
      syncState: meta.syncState ?? 'recording',
    };
    this.sessions.set(meta.id, record);
    return record;
  }

  async updateSession(
    id: string,
    patch: JournalSessionPatch,
  ): Promise<JournalSessionRecord | null> {
    const record = this.sessions.get(id);
    if (!record) return null;
    for (const [key, value] of Object.entries(patch)) {
      if (value !== undefined) {
        (record as unknown as Record<string, unknown>)[key] = value;
      }
    }
    return record;
  }

  async listSessions(): Promise<JournalSessionRecord[]> {
    return [...this.sessions.values()];
  }

  async getSession(id: string): Promise<JournalSessionRecord | null> {
    return this.sessions.get(id) ?? null;
  }

  async getSegmentBlob(sessionId: string, seq: number): Promise<Blob | null> {
    return this.blobs.get(`${sessionId}:${seq}`) ?? null;
  }

  async markSynced(sessionId: string, seqs: number[]): Promise<void> {
    this.syncedCalls.push({ sessionId, seqs });
    const record = this.sessions.get(sessionId);
    if (record) record.syncedSeqs = [...new Set([...record.syncedSeqs, ...seqs])].sort();
  }

  async clearBackedUp(sessionId: string, seqs: number[]): Promise<void> {
    this.clearedCalls.push({ sessionId, seqs });
    const record = this.sessions.get(sessionId);
    if (record) {
      record.clearedSeqs = [...new Set([...record.clearedSeqs, ...seqs])].sort();
      for (const seq of seqs) this.blobs.delete(`${sessionId}:${seq}`);
    }
  }

  async deleteSession(id: string): Promise<void> {
    this.sessions.delete(id);
    if (!this.tombstones.includes(id)) this.tombstones.push(id);
  }

  async listTombstones(): Promise<string[]> {
    return [...this.tombstones];
  }

  async totalBytes(): Promise<number> {
    let total = 0;
    for (const record of this.sessions.values()) {
      for (const seg of record.segments) {
        if (!record.clearedSeqs.includes(seg.seq)) total += seg.bytes;
      }
    }
    return total;
  }
}

class FakeApi implements JournalUploadApi {
  calls: string[] = [];
  creates: CreateJournalSessionInput[] = [];
  completions: CompleteSessionInput[] = [];
  puts: Array<{ entryId: string; seq: number; segmentId: string; sha256: string }> = [];
  headResult: (entryId: string, seq: number) => HeadSegmentResult = (_id, seq) => ({
    storedBytes: seq === 99 ? 1 : 0,
    sha256: null,
  });
  headError: unknown = null;
  putErrorFor: ((entryId: string, seq: number) => unknown) | null = null;
  putAckOverride: Partial<PutSegmentAck> | null = null;
  serverSessions: JournalServerSession[] = [];

  async createSession(input: CreateJournalSessionInput): Promise<unknown> {
    this.calls.push(`create:${input.entryId}`);
    this.creates.push(input);
    return { id: input.entryId };
  }

  async headSegment(entryId: string, seq: number): Promise<HeadSegmentResult> {
    this.calls.push(`head:${seq}`);
    if (this.headError) throw this.headError;
    return this.headResult(entryId, seq);
  }

  async putSegment(
    entryId: string,
    seq: number,
    blob: Blob,
    opts: { segmentId: string; sha256: string },
  ): Promise<PutSegmentAck> {
    this.calls.push(`put:${seq}`);
    const failure = this.putErrorFor?.(entryId, seq);
    if (failure) throw failure;
    this.puts.push({ entryId, seq, segmentId: opts.segmentId, sha256: opts.sha256 });
    return {
      segmentId: opts.segmentId,
      seq,
      sha256: opts.sha256,
      storedBytes: blob.size,
      duplicate: false,
      ...this.putAckOverride,
    };
  }

  async completeSession(
    entryId: string,
    input: CompleteSessionInput,
  ): Promise<{ state: string; missingSeqs: number[] }> {
    this.calls.push(`complete:${entryId}`);
    this.completions.push(input);
    return { state: 'server_verified', missingSeqs: [] };
  }

  async listSessions(): Promise<JournalServerSession[]> {
    this.calls.push('list');
    return this.serverSessions;
  }
}

function serverRow(overrides: Partial<JournalServerSession> = {}): JournalServerSession {
  return {
    entryId: 'sess-1',
    id: 'sess-1',
    sessionId: 'sess-1',
    deviceId: 'dev-1',
    capturedAt: '2026-01-01T21:00:00.000Z',
    state: 'server_verified',
    transcriptStatus: 'pending',
    summaryStatus: 'pending',
    backupVerifiedAt: null,
    offloadedAt: null,
    durationSec: 60,
    segmentCount: 2,
    ...overrides,
  };
}

function makeUploader(vault: FakeVault, api: FakeApi, nowRef: { now: number }) {
  const sleeps: number[] = [];
  const breaker = new CircuitBreaker({
    threshold: 3,
    cooldownMs: 60_000,
    now: () => nowRef.now,
  });
  const uploader = new JournalUploader({
    vault,
    api,
    hashSha256: fakeHash,
    now: () => nowRef.now,
    random: () => 0,
    sleep: async (ms) => {
      sleeps.push(ms);
    },
    breaker,
  });
  return { uploader, breaker, sleeps };
}

describe('CircuitBreaker', () => {
  it('opens after 3 failures and half-opens after the injected cooldown', () => {
    let now = 1_000_000;
    const breaker = new CircuitBreaker({
      threshold: 3,
      cooldownMs: 60_000,
      now: () => now,
    });

    expect(breaker.allow()).toBe(true);
    breaker.recordFailure();
    breaker.recordFailure();
    expect(breaker.failures).toBe(2);
    expect(breaker.allow()).toBe(true);

    breaker.recordFailure();
    expect(breaker.failures).toBe(3);
    expect(breaker.allow()).toBe(false);

    now += 59_000;
    expect(breaker.allow()).toBe(false);
    now += 1_000;
    expect(breaker.allow()).toBe(true);

    breaker.recordSuccess();
    expect(breaker.failures).toBe(0);
    expect(breaker.allow()).toBe(true);
  });
});

describe('backoffDelayMs', () => {
  it('doubles from 1 s, is jittered by the injected random, and caps at 15 min', () => {
    expect(backoffDelayMs(0, () => 0)).toBe(1_000);
    expect(backoffDelayMs(1, () => 0)).toBe(2_000);
    expect(backoffDelayMs(2, () => 0)).toBe(4_000);
    expect(backoffDelayMs(2, () => 0.5)).toBe(4_500);
    expect(backoffDelayMs(20, () => 0)).toBe(15 * 60_000);
  });
});

describe('JournalUploader', () => {
  it('uploads each segment after a HEAD miss and completes last', async () => {
    const vault = new FakeVault();
    vault.add(recordOf('sess-1', ['aaa', 'bbbb']), ['aaa', 'bbbb']);
    const api = new FakeApi();
    const { uploader } = makeUploader(vault, api, { now: 0 });

    const result = await uploader.syncSession('sess-1');

    expect(result).toEqual({ ackedSeqs: [0, 1], complete: true });
    expect(api.calls).toEqual([
      'create:sess-1',
      'head:0',
      'put:0',
      'head:1',
      'put:1',
      'complete:sess-1',
      'list',
    ]);
    expect(api.puts).toEqual([
      { entryId: 'sess-1', seq: 0, segmentId: 'dev-1:sess-1:0', sha256: 'hash-aaa' },
      { entryId: 'sess-1', seq: 1, segmentId: 'dev-1:sess-1:1', sha256: 'hash-bbbb' },
    ]);
    expect(vault.syncedCalls).toEqual([
      { sessionId: 'sess-1', seqs: [0] },
      { sessionId: 'sess-1', seqs: [1] },
    ]);
  });

  it('skips the PUT when HEAD reports the full local size already stored', async () => {
    const vault = new FakeVault();
    vault.add(recordOf('sess-1', ['aaa']), ['aaa']);
    const api = new FakeApi();
    api.headResult = () => ({ storedBytes: 3, sha256: 'hash-aaa' });
    const { uploader } = makeUploader(vault, api, { now: 0 });

    const result = await uploader.syncSession('sess-1');

    expect(result).toEqual({ ackedSeqs: [0], complete: true });
    expect(api.puts).toEqual([]);
    expect(vault.syncedCalls).toEqual([{ sessionId: 'sess-1', seqs: [0] }]);
  });

  it('sends the seeded prompt/tz and energy/mood patched via updateSession', async () => {
    const vault = new FakeVault();
    vault.add(recordOf('sess-1', ['aaa']), ['aaa']);
    await vault.updateSession('sess-1', {
      promptText: 'What happened today?',
      tzOffsetMin: 330,
      energy1To10: 7,
      mood1To5: 4,
    });
    const api = new FakeApi();
    const { uploader } = makeUploader(vault, api, { now: 0 });

    await expect(uploader.syncSession('sess-1')).resolves.toEqual({
      ackedSeqs: [0],
      complete: true,
    });

    expect(api.creates).toHaveLength(1);
    expect(api.creates[0]).toMatchObject({
      entryId: 'sess-1',
      sessionId: 'sess-1',
      deviceId: 'dev-1',
      capturedAt: '2026-01-01T21:00:00.000Z',
      tzOffsetMin: 330,
      modality: 'video',
      promptText: 'What happened today?',
      energy1To10: 7,
      mood1To5: 4,
    });
    // Complete carries the record's real (vault-maintained) duration.
    expect(api.completions[0]).toMatchObject({ durationSec: 30, segmentCount: 1 });
  });

  it('does not mark synced or complete when the PUT ack does not advance', async () => {
    const vault = new FakeVault();
    vault.add(recordOf('sess-1', ['aaa']), ['aaa']);
    const api = new FakeApi();
    api.putAckOverride = { storedBytes: 1 };
    const { uploader } = makeUploader(vault, api, { now: 0 });

    const result = await uploader.syncSession('sess-1');

    expect(result).toEqual({ ackedSeqs: [], complete: false });
    expect(vault.syncedCalls).toEqual([]);
    expect(api.calls.some((c) => c.startsWith('complete'))).toBe(false);
  });

  it('opens the circuit after repeated retryable failures and makes no calls while open', async () => {
    const vault = new FakeVault();
    vault.add(recordOf('sess-1', ['aaa']), ['aaa']);
    const api = new FakeApi();
    api.headError = new CoreError('boom', 500);
    const nowRef = { now: 1_000_000 };
    const { uploader, breaker, sleeps } = makeUploader(vault, api, nowRef);

    await expect(uploader.syncSession('sess-1')).resolves.toEqual({
      ackedSeqs: [],
      complete: false,
    });
    expect(sleeps).toEqual([1_000, 2_000]);
    expect(breaker.allow()).toBe(false);

    const callsWhileOpen = api.calls.length;
    await expect(uploader.syncSession('sess-1')).resolves.toEqual({
      ackedSeqs: [],
      complete: false,
    });
    expect(api.calls).toHaveLength(callsWhileOpen);

    // After cooldown the half-open probe goes through and can succeed.
    api.headError = null;
    nowRef.now += 60_000;
    await expect(uploader.syncSession('sess-1')).resolves.toEqual({
      ackedSeqs: [0],
      complete: true,
    });
  });

  it('stops only the poisoned session on a non-retryable 4xx', async () => {
    const vault = new FakeVault();
    vault.add(recordOf('sess-bad', ['aaa']), ['aaa']);
    vault.add(recordOf('sess-good', ['ccc']), ['ccc']);
    const api = new FakeApi();
    api.putErrorFor = (entryId) =>
      entryId === 'sess-bad' ? new CoreError('bad segment', 422) : null;
    const { uploader, breaker } = makeUploader(vault, api, { now: 0 });

    await uploader.syncAll();

    expect(api.puts.map((p) => p.entryId)).toEqual(['sess-good']);
    expect(api.calls).toContain('complete:sess-good');
    expect(api.calls).not.toContain('complete:sess-bad');
    expect(breaker.failures).toBe(0);
  });

  it('surfaces a re-pair hint on 401/403 instead of retrying', async () => {
    const vault = new FakeVault();
    vault.add(recordOf('sess-1', ['aaa']), ['aaa']);
    const api = new FakeApi();
    api.headError = new CoreError('unauthorized', 401);
    const { uploader } = makeUploader(vault, api, { now: 0 });

    await expect(uploader.syncSession('sess-1')).rejects.toBeInstanceOf(
      JournalRePairRequiredError,
    );
    await expect(uploader.syncSession('sess-1')).rejects.toThrow(/re-pair/i);
  });

  it('never PUTs a tombstoned session', async () => {
    const vault = new FakeVault();
    vault.add(recordOf('sess-1', ['aaa']), ['aaa']);
    vault.tombstones = ['sess-1'];
    const api = new FakeApi();
    const { uploader } = makeUploader(vault, api, { now: 0 });

    await expect(uploader.syncSession('sess-1')).resolves.toEqual({
      ackedSeqs: [],
      complete: false,
    });
    await uploader.syncAll();
    expect(api.calls).toEqual([]);
    expect(api.puts).toEqual([]);
  });

  it('test_uploader_never_reuploads_deleted_entry', async () => {
    const vault = new FakeVault();
    vault.add(recordOf('sess-1', ['aaa']), ['aaa']);
    const api = new FakeApi();
    const { uploader } = makeUploader(vault, api, { now: 0 });

    await uploader.syncSession('sess-1');
    expect(api.puts).toHaveLength(1);

    await vault.deleteSession('sess-1');
    // Simulate a stale listing resurfacing the entry on a later sync pass.
    vault.add(recordOf('sess-1', ['aaa']), ['aaa']);
    await uploader.syncAll();
    await uploader.syncSession('sess-1');

    expect(api.puts).toHaveLength(1);
    expect(api.calls.filter((c) => c === 'put:0')).toHaveLength(1);
  });

  it('short-circuits a fully-synced server-verified session (probe only, no create/PUT)', async () => {
    const vault = new FakeVault();
    const rec = recordOf('sess-1', ['aaa', 'bbbb']);
    rec.syncedSeqs = [0, 1];
    vault.add(rec, ['aaa', 'bbbb']);
    const api = new FakeApi();
    api.serverSessions = [serverRow({ segmentCount: 2 })];
    const { uploader } = makeUploader(vault, api, { now: 0 });

    await expect(uploader.syncSession('sess-1')).resolves.toEqual({
      ackedSeqs: [0, 1],
      complete: true,
    });
    // One cheap list probe; zero create/PUT/complete churn.
    expect(api.calls).toEqual(['list']);
    expect(api.creates).toEqual([]);
    expect(api.puts).toEqual([]);
    expect(api.completions).toEqual([]);

    // A second pass is likewise probe-only.
    api.calls.length = 0;
    await expect(uploader.syncSession('sess-1')).resolves.toEqual({
      ackedSeqs: [0, 1],
      complete: true,
    });
    expect(api.calls).toEqual(['list']);
  });

  it('short-circuit still clears device copies once backup-verified', async () => {
    const vault = new FakeVault();
    const rec = recordOf('sess-1', ['aaa', 'bbbb']);
    rec.syncedSeqs = [0, 1];
    vault.add(rec, ['aaa', 'bbbb']);
    const api = new FakeApi();
    api.serverSessions = [
      serverRow({ segmentCount: 2, backupVerifiedAt: '2026-01-02T00:00:00.000Z' }),
    ];
    const { uploader } = makeUploader(vault, api, { now: 0 });

    await expect(uploader.syncSession('sess-1')).resolves.toEqual({
      ackedSeqs: [0, 1],
      complete: true,
    });
    expect(api.creates).toEqual([]);
    expect(api.puts).toEqual([]);
    expect(vault.clearedCalls).toEqual([{ sessionId: 'sess-1', seqs: [0, 1] }]);
  });

  it('resumes a partial session (1 of 3 acked) with create + PUTs for the missing only', async () => {
    const vault = new FakeVault();
    const rec = recordOf('sess-1', ['aaa', 'bbbb', 'ccccc']);
    rec.syncedSeqs = [0];
    vault.add(rec, ['aaa', 'bbbb', 'ccccc']);
    const api = new FakeApi();
    api.serverSessions = [serverRow({ segmentCount: 3 })];
    const { uploader } = makeUploader(vault, api, { now: 0 });

    await expect(uploader.syncSession('sess-1')).resolves.toEqual({
      ackedSeqs: [0, 1, 2],
      complete: true,
    });
    expect(api.creates).toHaveLength(1);
    expect(api.creates[0].entryId).toBe('sess-1');
    expect(api.puts.map((p) => p.seq)).toEqual([1, 2]);
    expect(api.completions).toHaveLength(1);
  });

  it('still creates when a fully-acked session has no verified server row (salvaged)', async () => {
    const vault = new FakeVault();
    const rec = recordOf('sess-1', ['aaa']);
    rec.syncedSeqs = [0];
    vault.add(rec, ['aaa']);
    const api = new FakeApi();
    api.serverSessions = [];
    const { uploader } = makeUploader(vault, api, { now: 0 });

    await expect(uploader.syncSession('sess-1')).resolves.toEqual({
      ackedSeqs: [0],
      complete: true,
    });
    expect(api.creates).toHaveLength(1);
    expect(api.creates[0].entryId).toBe('sess-1');
    expect(api.puts).toEqual([]);
    expect(api.completions).toHaveLength(1);
  });

  it('test_device_copy_cleared_only_after_backup_verified', async () => {
    const vault = new FakeVault();
    vault.add(recordOf('sess-1', ['aaa', 'bbbb']), ['aaa', 'bbbb']);
    const api = new FakeApi();
    api.serverSessions = [serverRow({ backupVerifiedAt: null })];
    const { uploader } = makeUploader(vault, api, { now: 0 });

    await expect(uploader.syncSession('sess-1')).resolves.toEqual({
      ackedSeqs: [0, 1],
      complete: true,
    });
    expect(vault.clearedCalls).toEqual([]);
    expect(await vault.getSegmentBlob('sess-1', 0)).not.toBeNull();

    // Still retained across further syncs while backup is unverified.
    await uploader.syncAll();
    expect(vault.clearedCalls).toEqual([]);

    api.serverSessions = [
      serverRow({ backupVerifiedAt: '2026-01-02T00:00:00.000Z' }),
    ];
    await uploader.syncAll();
    expect(vault.clearedCalls).toEqual([{ sessionId: 'sess-1', seqs: [0, 1] }]);
    expect(await vault.getSegmentBlob('sess-1', 0)).toBeNull();
  });
});

describe('sha256Hex (default hash)', () => {
  it.runIf(typeof globalThis.crypto?.subtle?.digest === 'function')(
    'matches the SHA-256 test vector for "abc"',
    async () => {
      await expect(sha256Hex(new Blob(['abc']))).resolves.toBe(
        'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad',
      );
    },
  );
});

describe('JournalApi wire contract', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  function jsonResponse(body: unknown, status = 200): Response {
    return new Response(JSON.stringify(body), {
      status,
      headers: { 'Content-Type': 'application/json' },
    });
  }

  function stubFetch(body: unknown, status = 200) {
    const mock = vi.fn().mockResolvedValue(jsonResponse(body, status));
    vi.stubGlobal('fetch', mock);
    return mock;
  }

  function api(): JournalApi {
    return new JournalApi(new CoreClient({ baseUrl: 'http://core' }));
  }

  it('creates a session with the snake_case Task 2 body and device bearer', async () => {
    localStorage.setItem('potaeto_device_token', 'test-token');
    const mock = stubFetch({ entry_id: 'sess-1', duplicate: true }, 200);
    const created = await api().createSession({
      entryId: 'sess-1',
      deviceId: 'dev-1',
      sessionId: 'sess-1',
      capturedAt: '2026-01-01T21:00:00.000Z',
      tzOffsetMin: 330,
      modality: 'video',
      promptText: 'What happened today?',
      energy1To10: 7,
      mood1To5: 4,
    });
    expect(created.entryId).toBe('sess-1');
    expect(mock.mock.calls[0][0]).toBe('http://core/v1/journal/sessions');
    const init = mock.mock.calls[0][1] as RequestInit;
    expect(init.method).toBe('POST');
    expect(JSON.parse(String(init.body))).toEqual({
      entry_id: 'sess-1',
      device_id: 'dev-1',
      session_id: 'sess-1',
      captured_at: '2026-01-01T21:00:00.000Z',
      tz_offset_min: 330,
      modality: 'video',
      prompt_text: 'What happened today?',
      energy_1_10: 7,
      mood_1_5: 4,
    });
    expect((init.headers as Record<string, string>).Authorization).toBe(
      'Bearer test-token',
    );
  });

  it('HEAD-probes headers-only: reads x-stored-bytes/x-sha256 from a body-less response', async () => {
    // Real HTTP HEAD responses carry no body; the frozen contract is the
    // x-stored-bytes / x-sha256 response headers only.
    const found = vi
      .fn()
      .mockResolvedValue(
        new Response(null, {
          status: 200,
          headers: { 'x-stored-bytes': '42', 'x-sha256': 'abc' },
        }),
      );
    vi.stubGlobal('fetch', found);
    await expect(api().headSegment('sess-1', 0)).resolves.toEqual({
      storedBytes: 42,
      sha256: 'abc',
    });
    expect(found.mock.calls[0][0]).toBe(
      'http://core/v1/journal/sessions/sess-1/segments/0',
    );
    expect((found.mock.calls[0][1] as RequestInit).method).toBe('HEAD');

    // Absent headers mean "not stored".
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(new Response(null, { status: 200 })),
    );
    await expect(api().headSegment('sess-1', 0)).resolves.toEqual({
      storedBytes: 0,
      sha256: null,
    });

    // 404 (nothing stored) also maps to zero bytes rather than an error.
    stubFetch({ detail: 'missing' }, 404);
    await expect(api().headSegment('sess-1', 0)).resolves.toEqual({
      storedBytes: 0,
      sha256: null,
    });
  });

  it('skips the PUT from HEAD headers alone, end to end through JournalApi', async () => {
    const vault = new FakeVault();
    vault.add(recordOf('sess-1', ['aaa']), ['aaa']);
    const methods: string[] = [];
    const fetchMock = vi.fn().mockImplementation(
      async (_url: string, init?: RequestInit) => {
        const method = init?.method ?? 'GET';
        methods.push(method);
        if (method === 'HEAD') {
          return new Response(null, {
            status: 200,
            headers: { 'x-stored-bytes': '3', 'x-sha256': 'hash-aaa' },
          });
        }
        if (method === 'POST') return jsonResponse({ entry_id: 'sess-1' });
        return jsonResponse({ sessions: [] });
      },
    );
    vi.stubGlobal('fetch', fetchMock);
    const uploader = new JournalUploader({
      vault,
      api: api(),
      hashSha256: fakeHash,
      now: () => 0,
      random: () => 0,
      sleep: async () => {},
    });

    await expect(uploader.syncSession('sess-1')).resolves.toEqual({
      ackedSeqs: [0],
      complete: true,
    });
    expect(methods).not.toContain('PUT');
    expect(vault.syncedCalls).toEqual([{ sessionId: 'sess-1', seqs: [0] }]);
  });

  it('PUTs segment bytes with X-Segment-Id and X-Sha256, not JSON content type', async () => {
    const mock = stubFetch({
      segment_id: 'dev-1:sess-1:0',
      seq: 0,
      sha256: 'hash-aaa',
      stored_bytes: 3,
      duplicate: false,
    });
    const blob = new Blob(['aaa'], { type: 'video/webm' });
    const ack = await api().putSegment('sess-1', 0, blob, {
      segmentId: 'dev-1:sess-1:0',
      sha256: 'hash-aaa',
    });
    expect(ack).toEqual({
      segmentId: 'dev-1:sess-1:0',
      seq: 0,
      sha256: 'hash-aaa',
      storedBytes: 3,
      duplicate: false,
    });
    const init = mock.mock.calls[0][1] as RequestInit;
    expect(init.method).toBe('PUT');
    expect(init.body).toBe(blob);
    const headers = init.headers as Record<string, string>;
    expect(headers['X-Segment-Id']).toBe('dev-1:sess-1:0');
    expect(headers['X-Sha256']).toBe('hash-aaa');
    expect(headers['Content-Type']).toBe('video/webm');
  });

  it('completes with the manifest body and lists backup_verified_at', async () => {
    const completeMock = stubFetch({ state: 'server_verified', missing_seqs: [] });
    await expect(
      api().completeSession('sess-1', {
        durationSec: 30,
        segmentCount: 1,
        manifestSha256: 'mh',
      }),
    ).resolves.toEqual({ state: 'server_verified', missingSeqs: [] });
    expect(completeMock.mock.calls[0][0]).toBe(
      'http://core/v1/journal/sessions/sess-1/complete',
    );
    expect(
      JSON.parse(String((completeMock.mock.calls[0][1] as RequestInit).body)),
    ).toEqual({ duration_sec: 30, segment_count: 1, manifest_sha256: 'mh' });

    stubFetch({
      sessions: [
        {
          entry_id: 'sess-1',
          session_id: 'sess-1',
          device_id: 'dev-1',
          captured_at: '2026-01-01T21:00:00.000Z',
          state: 'server_verified',
          transcript_status: 'done',
          backup_verified_at: '2026-01-02T00:00:00.000Z',
          offloaded_at: null,
        },
      ],
    });
    const rows = await api().listSessions();
    expect(rows[0]).toMatchObject({
      entryId: 'sess-1',
      transcriptStatus: 'done',
      backupVerifiedAt: '2026-01-02T00:00:00.000Z',
    });
  });

  it('parses the spec §8.1 summary shape (one_verbatim_quote) in entry detail', async () => {
    stubFetch({
      entry_id: 'sess-1',
      session_id: 'sess-1',
      device_id: 'dev-1',
      captured_at: '2026-01-01T21:00:00.000Z',
      state: 'server_verified',
      transcript_status: 'done',
      summary_status: 'done',
      crisis_flag: 0,
      transcript_text: 'hello there',
      transcript_words_json: JSON.stringify([{ start: 0, end: 1, text: 'hello' }]),
      summary_json: JSON.stringify({
        facts: ['Went for a walk'],
        people: [],
        open_loops: ['Call the bank'],
        one_verbatim_quote: 'the exact words I said',
        mood_language: 'calm',
      }),
    });

    const detail = await api().getSessionDetail('sess-1');
    expect(detail.summary).toMatchObject({
      facts: ['Went for a walk'],
      openLoops: ['Call the bank'],
      verbatimQuote: 'the exact words I said',
      moodLanguage: 'calm',
    });
    expect(detail.transcriptWords).toEqual([{ start: 0, end: 1, text: 'hello' }]);
  });

  it('turns a 507 disk-guard rejection into a CoreError the uploader can classify', async () => {
    stubFetch({ detail: 'disk reserve' }, 507);
    await expect(
      api().putSegment('sess-1', 0, new Blob(['aaa']), {
        segmentId: 'dev-1:sess-1:0',
        sha256: 'hash-aaa',
      }),
    ).rejects.toMatchObject({ name: 'CoreError', status: 507 });
  });
});
