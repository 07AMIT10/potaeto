/**
 * Typed audiobook-library API on top of `CoreClient`.
 *
 * Every call reuses the client's base URL and `credentials: 'include'` so the
 * paired-device cookie authenticates the request. Wire rows are snake_case and
 * are normalized here into the camelCase types in `./types`.
 */

import { CoreClient, CoreError } from '@/lib/core/client';
import type {
  Bookmark,
  Chapter,
  ImportJob,
  LibraryStatus,
  LibriVoxResult,
  MediaTicket,
  MediaVariant,
  ProgressInput,
  RecordingSummary,
  UploadInput,
  VariantAvailability,
  WorkDetail,
  WorkProgress,
  WorkSummary,
} from './types';

type Wire = Record<string, unknown>;

function isRecord(value: unknown): value is Wire {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function wire(value: unknown): Wire {
  return isRecord(value) ? value : {};
}

function num(value: unknown, fallback = 0): number {
  const parsed = typeof value === 'string' ? Number(value) : value;
  return typeof parsed === 'number' && Number.isFinite(parsed) ? parsed : fallback;
}

function int(value: unknown, fallback = 0): number {
  return Math.trunc(num(value, fallback));
}

function str(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value : null;
}

function listOf<T>(value: unknown, key: string, normalize: (raw: unknown) => T): T[] {
  const rows = Array.isArray(value) ? value : isRecord(value) && Array.isArray(value[key]) ? value[key] : [];
  return rows.map(normalize);
}

function normalizeCounts(value: unknown): Record<string, number> {
  if (typeof value === 'string') {
    try {
      return normalizeCounts(JSON.parse(value) as unknown);
    } catch {
      return {};
    }
  }
  const raw = wire(value);
  const counts: Record<string, number> = {};
  for (const [key, entry] of Object.entries(raw)) {
    if (typeof entry === 'number' && Number.isFinite(entry)) {
      counts[key] = entry;
    }
  }
  return counts;
}

function normalizeVariants(value: unknown): VariantAvailability {
  const raw = wire(value);
  return { m4b: Boolean(raw.m4b), hls: Boolean(raw.hls) };
}

export function normalizeChapter(raw: unknown): Chapter {
  const row = wire(raw);
  return {
    id: str(row.id) ?? '',
    chapterNo: int(row.chapter_no),
    title: str(row.title) ?? 'Untitled chapter',
    startSeconds: num(row.start_seconds),
    endSeconds: num(row.end_seconds),
    durationSeconds: num(row.duration_seconds),
    assetId: str(row.asset_id),
  };
}

export function normalizeWork(raw: unknown): WorkSummary {
  const row = wire(raw);
  return {
    id: str(row.id) ?? '',
    title: str(row.title) ?? 'Untitled book',
    author: str(row.author),
    narrator: str(row.narrator),
    language: str(row.language),
    description: str(row.description),
    source: str(row.source),
    totalSeconds: num(row.total_seconds ?? row.duration_seconds),
    chapterCount: int(row.chapter_count),
    status: str(row.status) ?? 'ready',
    updatedAt: str(row.updated_at),
    coverUrl: str(row.cover_url),
    assetId: str(row.asset_id),
    variants: normalizeVariants(row.variants),
  };
}

function normalizeRecording(raw: unknown): RecordingSummary {
  const row = wire(raw);
  return {
    id: str(row.id) ?? '',
    workId: str(row.work_id) ?? '',
    source: str(row.source),
    title: str(row.title) ?? 'Untitled recording',
    narrator: str(row.narrator),
    language: str(row.language),
    totalSeconds: num(row.total_seconds),
    chapterCount: int(row.chapter_count),
    status: str(row.status) ?? 'ready',
  };
}

export function normalizeProgress(raw: unknown): WorkProgress {
  const row = wire(raw);
  return {
    workId: str(row.work_id) ?? '',
    chapterId: str(row.chapter_id),
    assetId: str(row.asset_id),
    positionSeconds: num(row.position_seconds),
    chapterStartSeconds: num(row.chapter_start_seconds),
    durationSeconds: num(row.duration_seconds),
    finished: Boolean(row.finished),
    updatedAt: str(row.updated_at),
  };
}

export function normalizeImport(raw: unknown): ImportJob {
  const row = wire(raw);
  const progress = typeof row.progress === 'number' ? row.progress : null;
  return {
    id: str(row.id) ?? '',
    kind: str(row.kind) ?? 'import',
    status: str(row.status) ?? 'queued',
    stage: str(row.stage),
    progress: progress === null ? null : Math.min(1, Math.max(0, progress)),
    remoteId: str(row.remote_id),
    workId: str(row.work_id),
    error: str(row.error),
    attempts: int(row.attempts),
    counts: normalizeCounts(row.counts ?? row.counts_json),
    createdAt: str(row.created_at),
    updatedAt: str(row.updated_at),
  };
}

export function normalizeLibriVox(raw: unknown): LibriVoxResult {
  const row = wire(raw);
  return {
    remoteId: str(row.remote_id) ?? '',
    title: str(row.title) ?? 'Untitled book',
    author: str(row.author),
    narrator: str(row.narrator),
    language: str(row.language),
    chapterCount: int(row.chapter_count),
    durationSeconds: num(row.duration_seconds),
    catalogUrl: str(row.catalog_url),
    iaIdentifier: str(row.ia_identifier),
  };
}

export function normalizeStatus(raw: unknown): LibraryStatus {
  const row = wire(raw);
  const capabilities = wire(row.capabilities);
  const storage = wire(row.storage);
  const counts = wire(row.counts);
  return {
    enabled: Boolean(row.enabled),
    capabilities: {
      ffprobe: Boolean(capabilities.ffprobe),
      ffmpeg: Boolean(capabilities.ffmpeg),
      mutagen: Boolean(capabilities.mutagen),
      canProbe: Boolean(capabilities.can_probe),
      canTranscode: Boolean(capabilities.can_transcode),
    },
    freeBytes: num(storage.free_bytes),
    workCount: int(counts.works),
    imports: normalizeCounts(row.imports),
  };
}

export function normalizeTicket(raw: unknown): MediaTicket {
  const row = wire(raw);
  return {
    assetId: str(row.asset_id) ?? '',
    token: str(row.token) ?? '',
    url: str(row.url) ?? '',
    expiresAt: num(row.expires_at),
    mimeType: str(row.mime_type) ?? 'audio/mpeg',
    bytes: num(row.bytes),
    durationSeconds: num(row.duration_seconds),
  };
}

async function errorMessage(response: Response, fallback: string): Promise<string> {
  try {
    const body = (await response.json()) as { detail?: unknown };
    if (typeof body.detail === 'string' && body.detail.trim()) {
      return body.detail;
    }
  } catch {
    // Not JSON: keep the status-based fallback.
  }
  return fallback;
}

async function requestJson<T>(
  client: CoreClient,
  path: string,
  init?: RequestInit,
): Promise<T> {
  const response = await client.fetch(path, init);
  if (!response.ok) {
    throw new CoreError(
      await errorMessage(response, `${path} failed (${response.status})`),
      response.status,
    );
  }
  return (await response.json()) as T;
}

export interface ListWorksParams {
  q?: string;
  source?: string;
  limit?: number;
  offset?: number;
}

function absoluteMediaUrl(client: CoreClient, url: string): string {
  // The core returns a relative /v1/... URL. A browser resolves it against the
  // current origin, but a native media engine treats it as a local file path.
  if (/^https?:\/\//i.test(url) || !url.startsWith('/')) return url;
  const base = client.getBaseUrl();
  return base ? `${base}${url}` : url;
}

export class LibraryApi {
  constructor(private readonly client: CoreClient) {}

  getClient(): CoreClient {
    return this.client;
  }

  /** Browse works, newest first; `q` matches title/author server-side. */
  async listWorks(params: ListWorksParams = {}): Promise<WorkSummary[]> {
    const query = new URLSearchParams();
    if (params.q?.trim()) query.set('q', params.q.trim());
    if (params.source?.trim()) query.set('source', params.source.trim());
    query.set('limit', String(params.limit ?? 50));
    query.set('offset', String(params.offset ?? 0));
    const raw = await requestJson<unknown>(this.client, `/v1/library/works?${query.toString()}`);
    return listOf(raw, 'works', normalizeWork);
  }

  /** Work detail with chapters, recordings, resume progress, and variants. */
  async getWork(workId: string, recordingId?: string): Promise<WorkDetail> {
    const query = recordingId ? `?recording_id=${encodeURIComponent(recordingId)}` : '';
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/library/works/${encodeURIComponent(workId)}${query}`,
    );
    const body = wire(raw);
    const workRow = wire(body.work ?? body);
    const work = normalizeWork({
      ...workRow,
      asset_id: body.asset_id ?? workRow.asset_id,
      variants: body.variants ?? workRow.variants,
    });
    const chapters = listOf(body.chapters, 'chapters', normalizeChapter);
    const recordings = listOf(body.recordings, 'recordings', normalizeRecording);
    const progress = body.progress ? normalizeProgress(body.progress) : null;
    return {
      ...work,
      // Older cores only returned chapters + progress; fall back to the sum.
      totalSeconds:
        work.totalSeconds ||
        chapters.reduce((sum, chapter) => sum + chapter.durationSeconds, 0),
      chapterCount: work.chapterCount || chapters.length,
      assetId: work.assetId ?? progress?.assetId ?? null,
      chapters,
      recordings,
      progress,
    };
  }

  /** Chapters for a work (and optional recording edition). */
  async listChapters(workId: string, recordingId?: string): Promise<Chapter[]> {
    const query = recordingId ? `?recording_id=${encodeURIComponent(recordingId)}` : '';
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/library/works/${encodeURIComponent(workId)}/chapters${query}`,
    );
    return listOf(raw, 'chapters', normalizeChapter);
  }

  /** Resume progress for a work; `null` when the listener never started it. */
  async getWorkProgress(workId: string): Promise<WorkProgress | null> {
    try {
      const raw = await requestJson<unknown>(
        this.client,
        `/v1/library/works/${encodeURIComponent(workId)}/progress`,
      );
      return normalizeProgress(raw);
    } catch (error) {
      if (error instanceof CoreError && error.status === 404) return null;
      throw error;
    }
  }

  /** Recent progress rows, used for the "Continue listening" row. */
  async listProgress(limit = 20): Promise<WorkProgress[]> {
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/library/progress?limit=${encodeURIComponent(String(limit))}`,
    );
    return listOf(raw, 'progress', normalizeProgress);
  }

  /** Persist listening position for one asset (server keeps last-write-wins). */
  async putProgress(assetId: string, input: ProgressInput): Promise<WorkProgress> {
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/library/progress/${encodeURIComponent(assetId)}`,
      {
        method: 'PUT',
        body: JSON.stringify({
          position_seconds: input.positionSeconds,
          duration_seconds: input.durationSeconds,
          ...(input.chapterId !== undefined ? { chapter_id: input.chapterId } : {}),
          ...(input.finished !== undefined ? { finished: input.finished } : {}),
        }),
      },
    );
    return normalizeProgress(raw);
  }

  /** Issue a media ticket. `hls` falls back to the M4B when unavailable. */
  async getTicket(assetId: string, variant: MediaVariant = 'm4b'): Promise<MediaTicket> {
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/library/assets/${encodeURIComponent(assetId)}/ticket`,
      {
        method: 'POST',
        body: JSON.stringify({ variant }),
      },
    );
    const ticket = normalizeTicket(raw);
    return { ...ticket, url: absoluteMediaUrl(this.client, ticket.url) };
  }

  /** Queue a LibriVox import by its remote (archive.org) identifier. */
  async importLibriVox(remoteId: string): Promise<ImportJob> {
    const raw = await requestJson<unknown>(this.client, '/v1/library/imports', {
      method: 'POST',
      body: JSON.stringify({ source: 'librivox', remote_id: remoteId }),
    });
    return normalizeImport(raw);
  }

  /** Ask the core to scan local library roots (paths are core-side only). */
  async scanLibrary(roots: string[]): Promise<ImportJob> {
    const raw = await requestJson<unknown>(this.client, '/v1/library/imports/scan', {
      method: 'POST',
      body: JSON.stringify({ roots }),
    });
    return normalizeImport(raw);
  }

  /**
   * Upload one audio file.
   *
   * Uses a raw `fetch` because `CoreClient.fetch` always sets a JSON content
   * type; the browser must add the multipart boundary itself.
   */
  async uploadBook(input: UploadInput): Promise<ImportJob> {
    const form = new FormData();
    form.append('file', input.file, input.file.name);
    if (input.title?.trim()) form.append('title', input.title.trim());
    if (input.author?.trim()) form.append('author', input.author.trim());

    const headers: Record<string, string> = {};
    if (typeof window !== 'undefined') {
      try {
        const token = localStorage.getItem('potaeto_device_token');
        if (token) headers.Authorization = `Bearer ${token}`;
      } catch {
        // Storage restricted: the HttpOnly device cookie still authenticates.
      }
    }
    const path = '/v1/library/imports/upload';
    const response = await fetch(`${this.client.getBaseUrl()}${path}`, {
      method: 'POST',
      credentials: 'include',
      headers,
      body: form,
    });
    if (!response.ok) {
      throw new CoreError(
        await errorMessage(response, `${path} failed (${response.status})`),
        response.status,
      );
    }
    return normalizeImport(await response.json());
  }

  /** Import queue rows, newest first. */
  async listImports(status?: string): Promise<ImportJob[]> {
    const query = new URLSearchParams();
    if (status?.trim()) query.set('status', status.trim());
    query.set('limit', '50');
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/library/imports?${query.toString()}`,
    );
    return listOf(raw, 'imports', normalizeImport);
  }

  /** Search LibriVox through the core proxy (no key or direct upstream call). */
  async searchLibriVox(q: string, limit = 20): Promise<LibriVoxResult[]> {
    const query = new URLSearchParams();
    query.set('q', q.trim());
    query.set('limit', String(limit));
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/library/sources/librivox/search?${query.toString()}`,
    );
    return listOf(raw, 'results', normalizeLibriVox);
  }

  /** Capabilities, storage headroom, and counts for the add screen. */
  async getStatus(): Promise<LibraryStatus> {
    return normalizeStatus(await requestJson<unknown>(this.client, '/v1/library/status'));
  }

  /** Saved bookmarks for a work. */
  async listBookmarks(workId: string): Promise<Bookmark[]> {
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/library/works/${encodeURIComponent(workId)}/bookmarks`,
    );
    return listOf(raw, 'bookmarks', normalizeBookmark);
  }

  /** Pin the current position as a bookmark. */
  async createBookmark(
    workId: string,
    input: { positionSeconds: number; assetId?: string | null; chapterId?: string | null; label?: string },
  ): Promise<Bookmark> {
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/library/works/${encodeURIComponent(workId)}/bookmarks`,
      {
        method: 'POST',
        body: JSON.stringify({
          position_seconds: input.positionSeconds,
          ...(input.assetId ? { asset_id: input.assetId } : {}),
          ...(input.chapterId ? { chapter_id: input.chapterId } : {}),
          ...(input.label ? { label: input.label } : {}),
        }),
      },
    );
    return normalizeBookmark(raw);
  }

  async deleteBookmark(bookmarkId: string): Promise<void> {
    const response = await this.client.fetch(
      `/v1/library/bookmarks/${encodeURIComponent(bookmarkId)}`,
      { method: 'DELETE' },
    );
    if (!response.ok && response.status !== 404) {
      throw new CoreError(
        await errorMessage(response, `delete bookmark failed (${response.status})`),
        response.status,
      );
    }
  }
}

export function normalizeBookmark(raw: unknown): Bookmark {
  const row = wire(raw);
  return {
    id: str(row.id) ?? '',
    workId: str(row.work_id) ?? '',
    chapterId: str(row.chapter_id),
    assetId: str(row.asset_id),
    positionSeconds: num(row.position_seconds),
    label: str(row.label),
    note: str(row.note),
    createdAt: str(row.created_at),
  };
}
