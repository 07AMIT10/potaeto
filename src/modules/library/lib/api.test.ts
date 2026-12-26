import { afterEach, describe, expect, it, vi } from 'vitest';
import { CoreClient, CoreError } from '@/lib/core/client';
import { LibraryApi } from './api';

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

describe('LibraryApi reads', () => {
  it('lists works with a search query and normalizes snake_case', async () => {
    const mock = fetchMock({
      works: [
        {
          id: 'w1',
          title: 'The Long Book',
          author: 'A Writer',
          narrator: null,
          language: 'en',
          description: null,
          source: 'librivox',
          total_seconds: 43440,
          chapter_count: 24,
          status: 'ready',
          updated_at: '2026-11-20T00:00:00Z',
        },
      ],
    });
    const api = new LibraryApi(client());

    const works = await api.listWorks({ q: 'long', limit: 10, offset: 20 });

    expect(mock.mock.calls[0][0]).toBe('http://core/v1/library/works?q=long&limit=10&offset=20');
    expect(works).toEqual([
      {
        id: 'w1',
        title: 'The Long Book',
        author: 'A Writer',
        narrator: null,
        language: 'en',
        description: null,
        source: 'librivox',
        totalSeconds: 43440,
        chapterCount: 24,
        status: 'ready',
        updatedAt: '2026-11-20T00:00:00Z',
        coverUrl: null,
        assetId: null,
        variants: { m4b: false, hls: false },
      },
    ]);
  });

  it('resolves a relative ticket URL against the core base', async () => {
    fetchMock({
      asset_id: 'a1',
      token: 't',
      url: '/v1/library/media/a1?t=t',
      expires_at: 123,
      mime_type: 'audio/mpeg',
      bytes: 10,
      duration_seconds: 1,
    });
    const api = new LibraryApi(client());

    const ticket = await api.getTicket('a1');

    expect(ticket.url).toBe('http://core/v1/library/media/a1?t=t');
  });

  it('flattens work detail and exposes asset/version/chapter/progress', async () => {
    fetchMock({
      work: {
        id: 'w1',
        title: 'The Long Book',
        author: 'A Writer',
        total_seconds: 0,
        chapter_count: 0,
        status: 'ready',
      },
      asset_id: 'a1',
      variants: { m4b: true, hls: true },
      chapters: [
        {
          id: 'c1',
          chapter_no: 1,
          title: 'One',
          start_seconds: 0,
          end_seconds: 1800,
          duration_seconds: 1800,
          asset_id: 'a1',
        },
      ],
      progress: {
        work_id: 'w1',
        chapter_id: 'c1',
        asset_id: 'a1',
        position_seconds: 3723,
        duration_seconds: 43440,
        finished: false,
        updated_at: '2026-11-21T00:00:00Z',
      },
      recordings: [
        {
          id: 'r1',
          work_id: 'w1',
          source: 'librivox',
          title: 'The Long Book',
          total_seconds: 43440,
          chapter_count: 24,
          status: 'ready',
        },
      ],
    });
    const api = new LibraryApi(client());

    const detail = await api.getWork('w1');

    expect(detail.id).toBe('w1');
    expect(detail.assetId).toBe('a1');
    expect(detail.variants).toEqual({ m4b: true, hls: true });
    expect(detail.chapters[0].startSeconds).toBe(0);
    expect(detail.chapters[0].assetId).toBe('a1');
    expect(detail.progress?.positionSeconds).toBe(3723);
    expect(detail.recordings[0].id).toBe('r1');
    // Missing total seconds are filled from the chapter list.
    expect(detail.totalSeconds).toBe(1800);
    expect(detail.chapterCount).toBe(1);
  });

  it('normalizes a null chapter asset for single-file recordings', async () => {
    fetchMock({
      work: { id: 'w1', title: 'One File' },
      asset_id: 'recording-asset',
      chapters: [
        {
          id: 'c1',
          chapter_no: 1,
          title: 'Only',
          start_seconds: 0,
          end_seconds: 3600,
          duration_seconds: 3600,
          asset_id: null,
        },
      ],
    });
    const api = new LibraryApi(client());

    const detail = await api.getWork('w1');

    expect(detail.assetId).toBe('recording-asset');
    expect(detail.chapters[0].assetId).toBeNull();
  });

  it('returns null progress for a 404 instead of throwing', async () => {
    fetchMock({ detail: 'progress_not_found' }, 404);
    const api = new LibraryApi(client());
    await expect(api.getWorkProgress('w1')).resolves.toBeNull();
  });

  it('rethrows non-404 progress errors with status and detail', async () => {
    fetchMock({ detail: 'core_unavailable' }, 503);
    const api = new LibraryApi(client());
    await expect(api.getWorkProgress('w1')).rejects.toMatchObject({
      name: 'CoreError',
      status: 503,
      message: 'core_unavailable',
    });
  });

  it('searches LibriVox through the proxy', async () => {
    const mock = fetchMock({
      results: [
        {
          remote_id: 'librivox-1',
          title: 'Pride and Prejudice',
          author: 'Jane Austen',
          narrator: 'A Reader',
          language: 'en',
          chapter_count: 61,
          duration_seconds: 43200,
          catalog_url: 'https://librivox.org/pride-and-prejudice',
          ia_identifier: 'pride_aj_1005',
        },
      ],
    });
    const api = new LibraryApi(client());

    const results = await api.searchLibriVox('pride');

    expect(mock.mock.calls[0][0]).toBe(
      'http://core/v1/library/sources/librivox/search?q=pride&limit=20',
    );
    expect(results[0]).toMatchObject({
      remoteId: 'librivox-1',
      title: 'Pride and Prejudice',
      chapterCount: 61,
      durationSeconds: 43200,
    });
  });

  it('normalizes status capabilities and counts', async () => {
    fetchMock({
      enabled: true,
      capabilities: { ffprobe: true, ffmpeg: false, mutagen: true, can_probe: true, can_transcode: false },
      storage: { free_bytes: 123456 },
      counts: { works: 7 },
      imports: { queued: 1, running: 0 },
    });
    const api = new LibraryApi(client());

    const status = await api.getStatus();

    expect(status.capabilities).toEqual({
      ffprobe: true,
      ffmpeg: false,
      mutagen: true,
      canProbe: true,
      canTranscode: false,
    });
    expect(status.freeBytes).toBe(123456);
    expect(status.workCount).toBe(7);
    expect(status.imports).toEqual({ queued: 1, running: 0 });
  });
});

describe('LibraryApi writes', () => {
  it('puts progress with snake_case fields', async () => {
    const mock = fetchMock({
      work_id: 'w1',
      asset_id: 'a1',
      position_seconds: 120,
      duration_seconds: 3600,
      finished: false,
    });
    const api = new LibraryApi(client());

    const progress = await api.putProgress('a1', {
      positionSeconds: 120,
      durationSeconds: 3600,
      chapterId: 'c1',
    });

    const [url, init] = mock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('http://core/v1/library/progress/a1');
    expect(init.method).toBe('PUT');
    expect(JSON.parse(init.body as string)).toEqual({
      position_seconds: 120,
      duration_seconds: 3600,
      chapter_id: 'c1',
    });
    expect(progress.positionSeconds).toBe(120);
  });

  it('requests a ticket for the chosen variant', async () => {
    const mock = fetchMock({
      asset_id: 'a1',
      token: 'tok',
      url: '/v1/library/hls/tok/index.m3u8',
      expires_at: 999,
      mime_type: 'application/vnd.apple.mpegurl',
      bytes: 123,
      duration_seconds: 3600,
    });
    const api = new LibraryApi(client());

    const ticket = await api.getTicket('a1', 'hls');

    const [url, init] = mock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('http://core/v1/library/assets/a1/ticket');
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body as string)).toEqual({ variant: 'hls' });
    expect(ticket.url).toBe('http://core/v1/library/hls/tok/index.m3u8');
    expect(ticket.expiresAt).toBe(999);
  });

  it('queues LibriVox imports with the remote id', async () => {
    const mock = fetchMock({ id: 'imp1', kind: 'librivox', status: 'queued' });
    const api = new LibraryApi(client());

    const job = await api.importLibriVox('librivox-1');

    const [url, init] = mock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('http://core/v1/library/imports');
    expect(JSON.parse(init.body as string)).toEqual({
      source: 'librivox',
      remote_id: 'librivox-1',
    });
    expect(job).toMatchObject({ id: 'imp1', kind: 'librivox', status: 'queued', counts: {} });
  });

  it('queues scans with the parsed roots', async () => {
    const mock = fetchMock({ id: 'imp2', kind: 'scan', status: 'queued' });
    const api = new LibraryApi(client());

    await api.scanLibrary(['/audiobooks', '/media/books']);

    const [, init] = mock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({ roots: ['/audiobooks', '/media/books'] });
  });

  it('uploads multipart without a JSON content type', async () => {
    const mock = fetchMock({ id: 'imp3', kind: 'upload', status: 'queued' });
    const api = new LibraryApi(client());
    const file = new File(['audio'], 'book.m4b', { type: 'audio/mp4' });

    const job = await api.uploadBook({ file, title: 'My Book', author: 'Me' });

    const [url, init] = mock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('http://core/v1/library/imports/upload');
    expect(init.method).toBe('POST');
    expect(init.credentials).toBe('include');
    expect(init.body).toBeInstanceOf(FormData);
    const body = init.body as FormData;
    expect(body.get('title')).toBe('My Book');
    expect(body.get('author')).toBe('Me');
    expect((body.get('file') as File).name).toBe('book.m4b');
    const headers = (init.headers ?? {}) as Record<string, string>;
    expect(headers['Content-Type']).toBeUndefined();
    expect(job.id).toBe('imp3');
  });

  it('normalizes import rows including JSON-encoded counts', async () => {
    fetchMock({
      imports: [
        {
          id: 'imp1',
          kind: 'librivox',
          status: 'failed',
          stage: 'download',
          progress: 0.5,
          remote_id: 'librivox-1',
          work_id: null,
          error: 'catalog_unavailable',
          attempts: 2,
          counts: '{"imported":3,"failed":1}',
          created_at: '2026-11-20T00:00:00Z',
          updated_at: '2026-11-20T01:00:00Z',
        },
      ],
    });
    const api = new LibraryApi(client());

    const [job] = await api.listImports();

    expect(job).toMatchObject({
      id: 'imp1',
      status: 'failed',
      stage: 'download',
      progress: 0.5,
      remoteId: 'librivox-1',
      error: 'catalog_unavailable',
      attempts: 2,
      counts: { imported: 3, failed: 1 },
    });
  });

  it('surfaces the core detail on a failed request', async () => {
    fetchMock({ detail: 'import_in_progress' }, 409);
    const api = new LibraryApi(client());

    const pending = api.importLibriVox('librivox-1');
    await expect(pending).rejects.toBeInstanceOf(CoreError);
    await expect(pending).rejects.toMatchObject({
      status: 409,
      message: 'import_in_progress',
    });
  });
});
