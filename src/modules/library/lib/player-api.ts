/**
 * Typed client for the player heartbeat and command queue.
 *
 * The core speaks snake_case; these helpers normalize the wire rows and build
 * the exact `PlayRequest` the shared audio store expects. Everything is scoped
 * by the paired device cookie through `CoreClient`.
 */

import { CoreClient, CoreError } from '@/lib/core/client';
import type { PlayRequest } from '@/modules/library/audio/types';
import { LibraryApi } from './api';
import type { Chapter, MediaTicket } from './types';

export const PLAYER_ACTIONS = [
  'play',
  'pause',
  'resume',
  'seek',
  'next_chapter',
  'prev_chapter',
  'set_speed',
] as const;

export type PlayerAction = (typeof PLAYER_ACTIONS)[number];
export type PlayerCommandAction = PlayerAction | 'unknown';
export type PlayerTransportStatus = 'idle' | 'playing' | 'paused';
export type PlayerAckStatus = 'applied' | 'failed';

type Wire = Record<string, unknown>;

function isRecord(value: unknown): value is Wire {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function wire(value: unknown): Wire {
  return isRecord(value) ? value : {};
}

function str(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value : null;
}

function num(value: unknown, fallback = 0): number {
  const parsed = typeof value === 'string' ? Number(value) : value;
  return typeof parsed === 'number' && Number.isFinite(parsed) ? parsed : fallback;
}

function nullableNum(value: unknown): number | null {
  if (value === null || value === undefined || value === '') return null;
  const parsed = typeof value === 'string' ? Number(value) : value;
  return typeof parsed === 'number' && Number.isFinite(parsed) ? parsed : null;
}

export function isPlayerAction(value: unknown): value is PlayerAction {
  return typeof value === 'string' && (PLAYER_ACTIONS as readonly string[]).includes(value);
}

/** Parse SQLite `YYYY-MM-DD HH:MM:SS` (UTC) and ISO strings consistently. */
export function parseServerTimestamp(value: string | null | undefined): number {
  if (!value) return Number.NaN;
  const trimmed = value.trim();
  const hasZone = /[zZ]$|[+-]\d{2}:?\d{2}$/.test(trimmed);
  return Date.parse(hasZone ? trimmed : `${trimmed.replace(' ', 'T')}Z`);
}

export interface PlayerWorkSummary {
  id: string;
  title: string;
  author: string | null;
  totalSeconds: number;
  chapterCount: number;
  source: string | null;
}

export interface PlayerChapterSummary {
  id: string;
  chapterNo: number;
  title: string;
  startSeconds: number;
  endSeconds: number;
  durationSeconds: number;
}

export interface PlayerAssetSummary {
  id: string;
  durationSeconds: number;
  mimeType: string;
  status: string;
}

/** `GET/PUT /v1/library/player`. */
export interface PlayerRemoteState {
  active: boolean;
  heartbeatAt: string | null;
  heartbeatAgeSeconds: number | null;
  work: PlayerWorkSummary | null;
  chapter: PlayerChapterSummary | null;
  asset: PlayerAssetSummary | null;
  positionSeconds: number;
  status: PlayerTransportStatus;
  rate: number;
  volume: number;
  deviceId: string | null;
  updatedAt: string | null;
}

/** One command row from the queue. */
export interface PlayerCommand {
  id: string;
  action: PlayerCommandAction;
  workId: string | null;
  chapterId: string | null;
  assetId: string | null;
  positionSeconds: number | null;
  chapterDelta: number | null;
  rate: number | null;
  issuedBy: string;
  createdAt: string | null;
  expiresAt: string | null;
}

export interface PlayerStateInput {
  workId?: string | null;
  chapterId?: string | null;
  assetId?: string | null;
  positionSeconds?: number;
  status?: PlayerTransportStatus;
  rate?: number;
  volume?: number;
  deviceId?: string | null;
}

export interface PlayerCommandInput {
  action: PlayerAction;
  workId?: string | null;
  chapterId?: string | null;
  assetId?: string | null;
  positionSeconds?: number | null;
  rate?: number | null;
}

export interface PlayerCommandQueued {
  ok: boolean;
  commandId: string;
  action: PlayerAction;
  work: PlayerWorkSummary | null;
  chapter: PlayerChapterSummary | null;
  assetId: string | null;
  positionSeconds: number | null;
}

export interface PendingPlayerCommands {
  commands: PlayerCommand[];
  latestId: string | null;
}

export function normalizePlayerWork(raw: unknown): PlayerWorkSummary | null {
  const row = wire(raw);
  const id = str(row.id);
  if (!id) return null;
  return {
    id,
    title: str(row.title) ?? 'Untitled book',
    author: str(row.author),
    totalSeconds: num(row.total_seconds),
    chapterCount: num(row.chapter_count),
    source: str(row.source),
  };
}

export function normalizePlayerChapter(raw: unknown): PlayerChapterSummary | null {
  const row = wire(raw);
  const id = str(row.id);
  if (!id) return null;
  return {
    id,
    chapterNo: num(row.chapter_no),
    title: str(row.title) ?? 'Untitled chapter',
    startSeconds: num(row.start_seconds),
    endSeconds: num(row.end_seconds),
    durationSeconds: num(row.duration_seconds),
  };
}

export function normalizePlayerAsset(raw: unknown): PlayerAssetSummary | null {
  const row = wire(raw);
  const id = str(row.id);
  if (!id) return null;
  return {
    id,
    durationSeconds: num(row.duration_seconds),
    mimeType: str(row.mime_type) ?? 'audio/mpeg',
    status: str(row.status) ?? 'ready',
  };
}

export function normalizePlayerState(raw: unknown): PlayerRemoteState {
  const row = wire(raw);
  const status = row.status === 'playing' || row.status === 'paused' ? row.status : 'idle';
  const age = nullableNum(row.heartbeat_age_seconds);
  return {
    active: Boolean(row.active),
    heartbeatAt: str(row.heartbeat_at),
    heartbeatAgeSeconds: age,
    work: normalizePlayerWork(row.work),
    chapter: normalizePlayerChapter(row.chapter),
    asset: normalizePlayerAsset(row.asset),
    positionSeconds: num(row.position_seconds),
    status,
    rate: num(row.rate, 1),
    volume: num(row.volume, 1),
    deviceId: str(row.device_id),
    updatedAt: str(row.updated_at),
  };
}

export function normalizePlayerCommand(raw: unknown): PlayerCommand {
  const row = wire(raw);
  return {
    id: str(row.id) ?? '',
    action: isPlayerAction(row.action) ? row.action : 'unknown',
    workId: str(row.work_id),
    chapterId: str(row.chapter_id),
    assetId: str(row.asset_id),
    positionSeconds: nullableNum(row.position_seconds),
    chapterDelta: nullableNum(row.chapter_delta),
    rate: nullableNum(row.rate),
    issuedBy: str(row.issued_by) ?? 'agent',
    createdAt: str(row.created_at),
    expiresAt: str(row.expires_at),
  };
}

export function normalizeQueuedCommand(raw: unknown): PlayerCommandQueued {
  const row = wire(raw);
  return {
    ok: Boolean(row.ok),
    commandId: str(row.command_id) ?? '',
    action: isPlayerAction(row.action) ? row.action : 'play',
    work: normalizePlayerWork(row.work),
    chapter: normalizePlayerChapter(row.chapter),
    assetId: str(row.asset_id),
    positionSeconds: nullableNum(row.position_seconds),
  };
}

async function errorMessage(response: Response, fallback: string): Promise<string> {
  try {
    const body = (await response.json()) as { detail?: unknown };
    if (typeof body.detail === 'string' && body.detail.trim()) return body.detail;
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

export class LibraryPlayerApi {
  constructor(private readonly client: CoreClient) {}

  async getState(): Promise<PlayerRemoteState> {
    return normalizePlayerState(
      await requestJson<unknown>(this.client, '/v1/library/player'),
    );
  }

  async putState(input: PlayerStateInput): Promise<PlayerRemoteState> {
    return normalizePlayerState(
      await requestJson<unknown>(this.client, '/v1/library/player', {
        method: 'PUT',
        body: JSON.stringify({
          ...(input.workId !== undefined ? { work_id: input.workId } : {}),
          ...(input.chapterId !== undefined ? { chapter_id: input.chapterId } : {}),
          ...(input.assetId !== undefined ? { asset_id: input.assetId } : {}),
          ...(input.positionSeconds !== undefined
            ? { position_seconds: Math.max(0, input.positionSeconds) }
            : {}),
          ...(input.status !== undefined ? { status: input.status } : {}),
          ...(input.rate !== undefined ? { rate: input.rate } : {}),
          ...(input.volume !== undefined ? { volume: input.volume } : {}),
          ...(input.deviceId !== undefined ? { device_id: input.deviceId } : {}),
        }),
      }),
    );
  }

  async enqueue(input: PlayerCommandInput): Promise<PlayerCommandQueued> {
    return normalizeQueuedCommand(
      await requestJson<unknown>(this.client, '/v1/library/player/commands', {
        method: 'POST',
        body: JSON.stringify({
          action: input.action,
          ...(input.workId !== undefined ? { work_id: input.workId } : {}),
          ...(input.chapterId !== undefined ? { chapter_id: input.chapterId } : {}),
          ...(input.assetId !== undefined ? { asset_id: input.assetId } : {}),
          ...(input.positionSeconds !== undefined && input.positionSeconds !== null
            ? { position_seconds: input.positionSeconds }
            : {}),
          ...(input.rate !== undefined && input.rate !== null ? { rate: input.rate } : {}),
        }),
      }),
    );
  }

  async pending(afterId: string | null = null): Promise<PendingPlayerCommands> {
    const query = afterId ? `?after_id=${encodeURIComponent(afterId)}` : '';
    const raw = wire(
      await requestJson<unknown>(
        this.client,
        `/v1/library/player/commands${query}`,
      ),
    );
    const rows = Array.isArray(raw.commands) ? raw.commands : [];
    return {
      commands: rows
        .map(normalizePlayerCommand)
        .filter((command) => Boolean(command.id)),
      latestId: str(raw.latest_id),
    };
  }

  async ack(
    commandId: string,
    status: PlayerAckStatus,
    result: Record<string, unknown> = {},
  ): Promise<void> {
    await requestJson<unknown>(
      this.client,
      `/v1/library/player/commands/${encodeURIComponent(commandId)}/ack`,
      {
        method: 'POST',
        body: JSON.stringify({ status, result }),
      },
    );
  }
}

/**
 * Resolve a queued `play` command into a full `PlayRequest`.
 *
 * `playback_commands` stores ids and a position, not a whole chapter manifest.
 * The work detail supplies the chapters (including per-file asset ids) and the
 * ticket endpoint supplies a playable URL.
 */
export async function resolvePlayRequest(
  library: Pick<LibraryApi, 'getWork' | 'getTicket'>,
  command: PlayerCommand,
): Promise<PlayRequest> {
  if (!command.workId) throw new Error('command_missing_work');
  const work = await library.getWork(command.workId).catch((error: unknown) => {
    if (error instanceof CoreError && error.status === 404) {
      throw new Error('work_not_found');
    }
    throw error;
  });

  const chapters = work.chapters;
  let chapter: Chapter | null =
    (command.chapterId
      ? chapters.find((item) => item.id === command.chapterId)
      : undefined) ??
    (command.positionSeconds !== null
      ? chapters.find(
          (item) =>
            command.positionSeconds! >= item.startSeconds &&
            (item.endSeconds <= 0 || command.positionSeconds! < item.endSeconds),
        )
      : undefined) ??
    chapters[0] ??
    null;

  const distinctAssets = new Set(
    chapters
      .map((item) => item.assetId)
      .filter((id): id is string => Boolean(id)),
  );
  const chapterPerFile = distinctAssets.size > 1;
  const assetId = command.assetId ?? chapter?.assetId ?? work.assetId;
  if (!assetId) throw new Error('asset_not_found');

  // Chapter files are originals served by the M4B ticket endpoint; use HLS for
  // single-file books only when no M4B variant exists.
  const variant = chapterPerFile
    ? 'm4b'
    : work.variants.m4b || !work.variants.hls
      ? 'm4b'
      : 'hls';

  let ticket: MediaTicket;
  try {
    ticket = await library.getTicket(assetId, variant);
  } catch (firstError) {
    if (variant === 'm4b' && (chapterPerFile || work.variants.hls)) {
      ticket = await library.getTicket(assetId, 'hls');
    } else {
      throw firstError;
    }
  }

  if (chapter === null && command.chapterId) {
    chapter = chapters.find((item) => item.id === command.chapterId) ?? null;
  }

  const durationSeconds =
    ticket.durationSeconds ||
    (chapter ? Math.max(0, chapter.endSeconds - chapter.startSeconds) : 0) ||
    work.totalSeconds;

  return {
    url: ticket.url,
    mediaId: assetId,
    assetId,
    workId: work.id,
    // The native reporter writes progress for this chapter while the app is
    // backgrounded, so carry the resolved chapter onto the request.
    ...(chapter?.id ? { chapterId: chapter.id } : {}),
    title: work.title,
    artist: work.author ?? 'Unknown author',
    durationMs: Math.round(durationSeconds * 1000),
    startPositionMs: Math.round(Math.max(0, command.positionSeconds ?? 0) * 1000),
    rate: command.rate ?? 1,
    isHls: ticket.url.includes('/hls/'),
    chapters: chapters.map((item) => ({
      title: item.title,
      startMs: Math.round(item.startSeconds * 1000),
      endMs: Math.round(item.endSeconds * 1000),
      assetId: item.assetId ?? null,
    })),
  };
}

/** Everything the bridge needs, backed by one `CoreClient`. */
export interface PlaybackBridgeApi {
  pending(afterId: string | null): Promise<PlayerCommand[]>;
  ack(
    commandId: string,
    status: PlayerAckStatus,
    result?: Record<string, unknown>,
  ): Promise<void>;
  putState(input: PlayerStateInput): Promise<PlayerRemoteState>;
  resolvePlay(command: PlayerCommand): Promise<PlayRequest>;
}

export function createPlaybackBridgeApi(client: CoreClient): PlaybackBridgeApi {
  const player = new LibraryPlayerApi(client);
  const library = new LibraryApi(client);
  return {
    pending: async (afterId) => (await player.pending(afterId)).commands,
    ack: (commandId, status, result) => player.ack(commandId, status, result),
    putState: (input) => player.putState(input),
    resolvePlay: (command) => resolvePlayRequest(library, command),
  };
}

/** Stable per-browser id so heartbeats can attribute the active player. */
export function getPlayerDeviceId(): string | null {
  if (typeof window === 'undefined') return null;
  const key = 'potaeto.player.device';
  try {
    const existing = window.localStorage.getItem(key);
    if (existing) return existing;
    const uuid = globalThis.crypto?.randomUUID?.();
    const id = uuid ?? `dev-${Math.random().toString(36).slice(2, 12)}`;
    window.localStorage.setItem(key, id);
    return id;
  } catch {
    return null;
  }
}
