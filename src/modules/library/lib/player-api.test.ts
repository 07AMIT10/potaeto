import { afterEach, describe, expect, it, vi } from 'vitest';
import { CoreClient } from '@/lib/core/client';
import {
  LibraryPlayerApi,
  normalizePlayerCommand,
  normalizePlayerState,
  parseServerTimestamp,
  resolvePlayRequest,
  type PlayerCommand,
} from './player-api';
import type { WorkDetail } from './types';

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function client(): CoreClient {
  return new CoreClient({ baseUrl: 'http://core' });
}

function fetchMock(body: unknown, status = 200) {
  const mock = vi.fn().mockResolvedValue(jsonResponse(body, status));
  vi.stubGlobal('fetch', mock);
  return mock;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('player wire normalization', () => {
  it('normalizes a state snapshot with nested book data', () => {
    const state = normalizePlayerState({
      active: true,
      heartbeat_at: '2026-11-23 01:00:00',
      heartbeat_age_seconds: 1.5,
      work: {
        id: 'w1',
        title: 'The Long Book',
        author: 'A Writer',
        total_seconds: 43440,
        chapter_count: 24,
        source: 'librivox',
      },
      chapter: {
        id: 'c2',
        chapter_no: 2,
        title: 'Middle',
        start_seconds: 1800,
        end_seconds: 3723,
        duration_seconds: 1923,
      },
      asset: {
        id: 'a1',
        duration_seconds: 43440,
        mime_type: 'audio/mp4',
        status: 'ready',
      },
      position_seconds: 3723,
      status: 'playing',
      rate: 1.25,
      volume: 0.8,
      device_id: 'd1',
      updated_at: '2026-11-23 01:00:01',
    });

    expect(state.active).toBe(true);
    expect(state.work?.title).toBe('The Long Book');
    expect(state.chapter).toMatchObject({ id: 'c2', chapterNo: 2 });
    expect(state.asset).toMatchObject({ id: 'a1', durationSeconds: 43440 });
    expect(state.status).toBe('playing');
    expect(state.rate).toBe(1.25);
  });

  it('turns unknown actions into a safe "unknown" command', () => {
    const command = normalizePlayerCommand({ id: 'pc1', action: 'explode' });
    expect(command.action).toBe('unknown');
    expect(command.workId).toBeNull();
  });

  it('parses SQLite UTC timestamps as UTC', () => {
    expect(parseServerTimestamp('2026-11-23 01:00:00')).toBe(
      Date.parse('2026-11-23T01:00:00Z'),
    );
    expect(parseServerTimestamp('2026-11-23T01:00:00.000Z')).toBe(
      Date.parse('2026-11-23T01:00:00Z'),
    );
  });
});

describe('LibraryPlayerApi', () => {
  it('writes a snake_case heartbeat body and reads the response', async () => {
    const mock = fetchMock({
      active: true,
      work: { id: 'w1', title: 'Book' },
      position_seconds: 12.5,
      status: 'playing',
    });
    const api = new LibraryPlayerApi(client());

    const state = await api.putState({
      workId: 'w1',
      chapterId: 'c1',
      assetId: 'a1',
      positionSeconds: 12.5,
      status: 'playing',
      rate: 1.25,
      volume: 0.8,
      deviceId: 'd1',
    });

    const [url, init] = mock.mock.calls[0];
    expect(url).toBe('http://core/v1/library/player');
    expect(init.method).toBe('PUT');
    expect(JSON.parse(init.body)).toEqual({
      work_id: 'w1',
      chapter_id: 'c1',
      asset_id: 'a1',
      position_seconds: 12.5,
      status: 'playing',
      rate: 1.25,
      volume: 0.8,
      device_id: 'd1',
    });
    expect(state.positionSeconds).toBe(12.5);
  });

  it('serializes an omitted-state heartbeat as device_id only', async () => {
    const mock = fetchMock({ active: true, status: 'idle' });
    await new LibraryPlayerApi(client()).putState({ deviceId: 'chat' });
    expect(JSON.parse(mock.mock.calls[0][1].body)).toEqual({ device_id: 'chat' });
  });

  it('passes after_id and normalizes the pending queue', async () => {
    const mock = fetchMock({
      commands: [
        {
          id: 'pc2',
          action: 'seek',
          work_id: 'w1',
          asset_id: 'a1',
          position_seconds: 42,
          expires_at: '2026-11-23 01:01:00',
        },
      ],
      latest_id: 'pc2',
    });
    const result = await new LibraryPlayerApi(client()).pending('pc1');

    expect(mock.mock.calls[0][0]).toBe(
      'http://core/v1/library/player/commands?after_id=pc1',
    );
    expect(result.latestId).toBe('pc2');
    expect(result.commands[0]).toMatchObject({
      id: 'pc2',
      action: 'seek',
      workId: 'w1',
      positionSeconds: 42,
    });
  });

  it('enqueues one typed command and normalizes the queued shape', async () => {
    const mock = fetchMock({
      ok: true,
      command_id: 'pc9',
      action: 'play',
      work: { id: 'w1', title: 'Book' },
      chapter: { id: 'c1', chapter_no: 1, title: 'One' },
      asset_id: 'a1',
      position_seconds: 0,
    });
    const queued = await new LibraryPlayerApi(client()).enqueue({
      action: 'play',
      workId: 'w1',
      chapterId: 'c1',
    });

    const body = JSON.parse(mock.mock.calls[0][1].body);
    expect(body).toEqual({ action: 'play', work_id: 'w1', chapter_id: 'c1' });
    expect(queued).toMatchObject({
      ok: true,
      commandId: 'pc9',
      action: 'play',
      assetId: 'a1',
    });
  });

  it('acks with the applied/failed body', async () => {
    const mock = fetchMock({ ok: true });
    await new LibraryPlayerApi(client()).ack('pc1', 'failed', {
      error: 'autoplay_blocked',
    });
    const [url, init] = mock.mock.calls[0];
    expect(url).toBe('http://core/v1/library/player/commands/pc1/ack');
    expect(JSON.parse(init.body)).toEqual({
      status: 'failed',
      result: { error: 'autoplay_blocked' },
    });
  });
});

function detail(overrides: Partial<WorkDetail> = {}): WorkDetail {
  return {
    id: 'w1',
    title: 'The Long Book',
    author: 'A Writer',
    narrator: null,
    language: 'en',
    description: null,
    source: 'librivox',
    totalSeconds: 100,
    chapterCount: 2,
    status: 'ready',
    updatedAt: null,
    coverUrl: null,
    assetId: 'a1',
    variants: { m4b: true, hls: false },
    chapters: [
      {
        id: 'c1',
        chapterNo: 1,
        title: 'One',
        startSeconds: 0,
        endSeconds: 50,
        durationSeconds: 50,
        assetId: null,
      },
      {
        id: 'c2',
        chapterNo: 2,
        title: 'Two',
        startSeconds: 50,
        endSeconds: 100,
        durationSeconds: 50,
        assetId: null,
      },
    ],
    progress: null,
    recordings: [],
    ...overrides,
  };
}

function command(overrides: Partial<PlayerCommand> = {}): PlayerCommand {
  return {
    id: 'pc1',
    action: 'play',
    workId: 'w1',
    chapterId: null,
    assetId: null,
    positionSeconds: 0,
    chapterDelta: null,
    rate: null,
    issuedBy: 'agent',
    createdAt: null,
    expiresAt: null,
    ...overrides,
  };
}

describe('resolvePlayRequest', () => {
  it('builds a single-file request at the queued position', async () => {
    const library = {
      getWork: vi.fn().mockResolvedValue(detail()),
      getTicket: vi.fn().mockResolvedValue({
        assetId: 'a1',
        token: 't',
        url: 'http://core/v1/library/media/a1?t=t',
        expiresAt: 1,
        mimeType: 'audio/mp4',
        bytes: 10,
        durationSeconds: 100,
      }),
    };

    const request = await resolvePlayRequest(
      library,
      command({ chapterId: 'c2', positionSeconds: 60 }),
    );

    expect(library.getTicket).toHaveBeenCalledWith('a1', 'm4b');
    expect(request.mediaId).toBe('a1');
    expect(request.workId).toBe('w1');
    expect(request.startPositionMs).toBe(60_000);
    expect(request.durationMs).toBe(100_000);
    expect(request.chapters.map((chapter) => chapter.startMs)).toEqual([0, 50_000]);
  });

  it('uses the chapter asset for a chapter-per-file book', async () => {
    const multifile = detail({
      chapters: [
        { ...detail().chapters[0], assetId: 'a1' },
        { ...detail().chapters[1], startSeconds: 0, assetId: 'a2' },
      ],
    });
    const library = {
      getWork: vi.fn().mockResolvedValue(multifile),
      getTicket: vi.fn().mockResolvedValue({
        assetId: 'a2',
        token: 't',
        url: 'http://core/v1/library/media/a2?t=t',
        expiresAt: 1,
        mimeType: 'audio/mpeg',
        bytes: 10,
        durationSeconds: 30,
      }),
    };

    const request = await resolvePlayRequest(
      library,
      command({ chapterId: 'c2', positionSeconds: 4 }),
    );

    expect(library.getTicket).toHaveBeenCalledWith('a2', 'm4b');
    expect(request.mediaId).toBe('a2');
    expect(request.startPositionMs).toBe(4_000);
    expect(request.durationMs).toBe(30_000);
  });
});
