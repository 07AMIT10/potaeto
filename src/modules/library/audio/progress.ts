/**
 * Listening-progress persistence.
 *
 * Reports are best-effort: offline, a rejected device session, or a backend
 * that has not shipped the endpoint yet must never interrupt playback or throw
 * into React. `keepalive` lets the final report survive a `pagehide`.
 */

import type { CoreClient } from '@/lib/core/client';

export interface ProgressUpdate {
  /** Recording-level asset id; the store uses `PlayRequest.mediaId`. */
  assetId: string;
  positionMs: number;
  durationMs?: number;
  completed?: boolean;
  /** Current chapter, so a single-file book keeps the right progress chapter. */
  chapterId?: string;
}

export interface ProgressSaveOptions {
  keepalive?: boolean;
}

export interface ProgressSink {
  save(update: ProgressUpdate, options?: ProgressSaveOptions): Promise<boolean>;
}

/** The subset of `CoreClient` needed here (keeps tests dependency-free). */
export interface ProgressTransport {
  fetch(path: string, init?: RequestInit): Promise<Response>;
}

export const NOOP_PROGRESS_SINK: ProgressSink = {
  save: () => Promise.resolve(false),
};

export function progressPath(assetId: string): string {
  return `/v1/library/progress/${encodeURIComponent(assetId)}`;
}

/**
 * Wire body (`snake_case`, matching `ProgressPut` in the FastAPI core).
 *
 * The core stores seconds, so the client's millisecond precision is reduced to
 * milliseconds-of-a-second (3 decimals) here, in one place.
 */
export function buildProgressBody(
  update: ProgressUpdate,
  now: Date = new Date(),
): Record<string, unknown> {
  const positionSeconds = Math.max(0, Math.round(update.positionMs)) / 1000;
  const body: Record<string, unknown> = {
    position_seconds: Math.round(positionSeconds * 1000) / 1000,
  };
  if (update.durationMs !== undefined && update.durationMs > 0) {
    body.duration_seconds = Math.round(update.durationMs / 1000);
  }
  if (update.completed !== undefined) {
    body.finished = update.completed;
  }
  if (update.chapterId) {
    body.chapter_id = update.chapterId;
  }
  body.client_updated_at = now.toISOString();
  return body;
}

/**
 * PUT one progress row. Resolves `false` for network errors and non-2xx
 * responses; it never rejects.
 */
export async function putProgress(
  transport: ProgressTransport,
  update: ProgressUpdate,
  options: ProgressSaveOptions = {},
): Promise<boolean> {
  if (!update.assetId) return false;
  try {
    const response = await transport.fetch(progressPath(update.assetId), {
      method: 'PUT',
      body: JSON.stringify(buildProgressBody(update)),
      ...(options.keepalive ? { keepalive: true } : {}),
    });
    return response.ok;
  } catch {
    return false;
  }
}

/**
 * Bind a sink to a `CoreClient` (auth cookie + bearer header + base URL) so
 * progress follows the same server the rest of the PWA talks to.
 */
export function createProgressSink(
  client: Pick<CoreClient, 'fetch'> | ProgressTransport,
): ProgressSink {
  return {
    save: (update, options) => putProgress(client, update, options),
  };
}
