/**
 * Typed notes API on top of `CoreClient`.
 *
 * Every call reuses the client's base URL and `credentials: 'include'` so the
 * paired-device cookie authenticates the request. Wire rows are snake_case and
 * are normalized here into the camelCase types in `./types`.
 */

import { CoreClient, CoreError } from '@/lib/core/client';
import type {
  AnchorType,
  ListNotesParams,
  Note,
  NoteCounts,
  NoteCreateInput,
  NoteList,
  NotePatchInput,
  NoteSource,
  NoteStatus,
} from './types';

type Wire = Record<string, unknown>;

const NOTE_SOURCES: readonly NoteSource[] = [
  'voice',
  'chat',
  'manual',
  'kindle',
  'audio',
  'import',
];
const NOTE_STATUSES: readonly NoteStatus[] = ['draft', 'confirmed', 'archived'];
const ANCHOR_TYPES: readonly AnchorType[] = ['none', 'goal', 'book', 'audio', 'day'];

function isRecord(value: unknown): value is Wire {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function wire(value: unknown): Wire {
  return isRecord(value) ? value : {};
}

function str(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value : null;
}

function text(value: unknown): string {
  return typeof value === 'string' ? value : '';
}

function int(value: unknown): number {
  const parsed = typeof value === 'string' ? Number(value) : value;
  return typeof parsed === 'number' && Number.isFinite(parsed) ? Math.trunc(parsed) : 0;
}

function asSource(value: unknown): NoteSource {
  return NOTE_SOURCES.includes(value as NoteSource) ? (value as NoteSource) : 'manual';
}

function asStatus(value: unknown): NoteStatus {
  return NOTE_STATUSES.includes(value as NoteStatus) ? (value as NoteStatus) : 'draft';
}

function asAnchorType(value: unknown): AnchorType {
  return ANCHOR_TYPES.includes(value as AnchorType) ? (value as AnchorType) : 'none';
}

function asTags(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.filter((tag): tag is string => typeof tag === 'string');
}

function normalizeCounts(raw: unknown): NoteCounts {
  const body = wire(raw);
  return {
    draft: int(body.draft),
    confirmed: int(body.confirmed),
    archived: int(body.archived),
  };
}

/** Normalize one wire note into the camelCase UI shape. */
export function normalizeNote(raw: unknown): Note {
  const row = wire(raw);
  const createdAt = str(row.created_at) ?? '';
  return {
    id: str(row.id) ?? '',
    userId: str(row.user_id) ?? '',
    title: text(row.title),
    quote: text(row.quote),
    body: text(row.body),
    source: asSource(row.source),
    status: asStatus(row.status),
    anchorType: asAnchorType(row.anchor_type),
    anchorId: str(row.anchor_id),
    anchorLabel: str(row.anchor_label),
    tags: asTags(row.tags),
    capturedAt: str(row.captured_at) ?? createdAt,
    confirmedAt: str(row.confirmed_at),
    createdAt,
    updatedAt: str(row.updated_at) ?? createdAt,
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

function createBody(input: NoteCreateInput): Record<string, unknown> {
  const body: Record<string, unknown> = { quote: input.quote };
  if (input.title !== undefined) body.title = input.title;
  if (input.body !== undefined) body.body = input.body;
  if (input.source !== undefined) body.source = input.source;
  if (input.anchorType !== undefined) body.anchor_type = input.anchorType;
  if (input.anchorId !== undefined) body.anchor_id = input.anchorId;
  if (input.anchorLabel !== undefined) body.anchor_label = input.anchorLabel;
  if (input.tags !== undefined) body.tags = input.tags;
  if (input.capturedAt !== undefined) body.captured_at = input.capturedAt;
  return body;
}

function patchBody(patch: NotePatchInput): Record<string, unknown> {
  const body: Record<string, unknown> = {};
  if (patch.title !== undefined) body.title = patch.title;
  if (patch.quote !== undefined) body.quote = patch.quote;
  if (patch.body !== undefined) body.body = patch.body;
  if (patch.tags !== undefined) body.tags = patch.tags;
  if (patch.anchorType !== undefined) body.anchor_type = patch.anchorType;
  if (patch.anchorId !== undefined) body.anchor_id = patch.anchorId;
  if (patch.anchorLabel !== undefined) body.anchor_label = patch.anchorLabel;
  return body;
}

export class NotesApi {
  constructor(private readonly client: CoreClient) {}

  /** List notes with search, status, and source filters. */
  async list(params: ListNotesParams = {}): Promise<NoteList> {
    const query = new URLSearchParams();
    if (params.status) query.set('status', params.status);
    if (params.source) query.set('source', params.source);
    if (params.anchorType) query.set('anchor_type', params.anchorType);
    if (params.anchorId) query.set('anchor_id', params.anchorId);
    if (params.q?.trim()) query.set('q', params.q.trim());
    if (params.limit !== undefined) query.set('limit', String(params.limit));
    if (params.offset !== undefined) query.set('offset', String(params.offset));
    const suffix = query.toString() ? `?${query.toString()}` : '';
    const raw = await requestJson<unknown>(this.client, `/v1/notes${suffix}`);
    const body = wire(raw);
    const rows = Array.isArray(body.notes) ? body.notes : [];
    return {
      notes: rows.map(normalizeNote),
      counts: normalizeCounts(body.counts),
    };
  }

  /** Non-deleted counts for drafts, confirmed notes, and archived notes. */
  async counts(): Promise<NoteCounts> {
    return normalizeCounts(
      await requestJson<unknown>(this.client, '/v1/notes/counts'),
    );
  }

  /** Fetch one note by id. */
  async get(id: string): Promise<Note> {
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/notes/${encodeURIComponent(id)}`,
    );
    return normalizeNote(raw);
  }

  /** Capture a new draft note. */
  async create(input: NoteCreateInput): Promise<Note> {
    const raw = await requestJson<unknown>(this.client, '/v1/notes', {
      method: 'POST',
      body: JSON.stringify(createBody(input)),
    });
    return normalizeNote(raw);
  }

  /** Edit a note without changing its status. */
  async update(id: string, patch: NotePatchInput): Promise<Note> {
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/notes/${encodeURIComponent(id)}`,
      {
        method: 'PATCH',
        body: JSON.stringify(patchBody(patch)),
      },
    );
    return normalizeNote(raw);
  }

  /** Confirm a draft, optionally applying corrections. */
  async confirm(id: string, patch: NotePatchInput = {}): Promise<Note> {
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/notes/${encodeURIComponent(id)}/confirm`,
      {
        method: 'POST',
        body: JSON.stringify(patchBody(patch)),
      },
    );
    return normalizeNote(raw);
  }

  /** Archive a note. */
  async archive(id: string): Promise<Note> {
    const raw = await requestJson<unknown>(
      this.client,
      `/v1/notes/${encodeURIComponent(id)}/archive`,
      { method: 'POST' },
    );
    return normalizeNote(raw);
  }

  /** Soft-delete a note; a missing note is treated as already gone. */
  async remove(id: string): Promise<void> {
    const response = await this.client.fetch(
      `/v1/notes/${encodeURIComponent(id)}`,
      { method: 'DELETE' },
    );
    if (!response.ok && response.status !== 404) {
      throw new CoreError(
        await errorMessage(response, `delete note failed (${response.status})`),
        response.status,
      );
    }
  }
}
