'use client';

/**
 * Applies agent-issued playback commands to the shared `PlayerStore`.
 *
 * The bridge is mounted by `PlayerProvider` (including the chat surface), so a
 * `library_play` from Po reaches the same audio engine the library UI uses. It
 * polls a short, expiring queue, acks each command, and writes a heartbeat so
 * the core can tell whether a player is actually connected.
 *
 * Every network operation is best-effort: a failed poll, ack, or heartbeat must
 * never interrupt audio that is already playing.
 */

import { useCallback, useEffect, useRef } from 'react';
import type { PlayerStore } from '@/modules/library/audio/store';
import {
  getPlayerDeviceId,
  parseServerTimestamp,
  type PlaybackBridgeApi,
  type PlayerCommand,
  type PlayerTransportStatus,
} from '@/modules/library/lib/player-api';

export interface PlaybackCommandBridgeProps {
  store: PlayerStore;
  api: PlaybackBridgeApi;
  /** How often to poll the command queue while the app is reachable. */
  pollMs?: number;
  /** Heartbeat cadence; the core treats > 90 s without one as no player. */
  heartbeatMs?: number;
  /** Minimum gap between position-driven reports. */
  reportThrottleMs?: number;
  /** Disable polling/heartbeats (tests, or an unpaired/offline surface). */
  enabled?: boolean;
  /** Injectable clock for tests. */
  now?: () => number;
  /** Override the stable browser id (tests). */
  deviceId?: string | null;
}

const MAX_SEEN_COMMANDS = 100;

const defaultNow = () => Date.now();

interface ApplyOutcome {
  ok: boolean;
  result?: Record<string, unknown>;
}

function isAutoplayBlocked(error: unknown): boolean {
  if (typeof DOMException !== 'undefined' && error instanceof DOMException) {
    return error.name === 'NotAllowedError';
  }
  return (
    typeof error === 'object' &&
    error !== null &&
    (error as { name?: unknown }).name === 'NotAllowedError'
  );
}

function statusFor(
  isPlaying: boolean,
  status: string,
  hasRequest: boolean,
): PlayerTransportStatus {
  if (isPlaying || status === 'buffering') return 'playing';
  if (!hasRequest || status === 'idle') return 'idle';
  return 'paused';
}

export function PlaybackCommandBridge({
  store,
  api,
  pollMs = 2_000,
  heartbeatMs = 15_000,
  reportThrottleMs = 4_000,
  enabled = true,
  now = defaultNow,
  deviceId,
}: PlaybackCommandBridgeProps) {
  const afterId = useRef<string | null>(null);
  const seen = useRef<Set<string>>(new Set());
  const inFlight = useRef(false);
  const lastReportAt = useRef(0);
  const lastReportKey = useRef('');
  const deviceRef = useRef<string | null>(deviceId ?? null);
  const reportNow = useRef<((force?: boolean) => void) | null>(null);
  const reportAfterCommand = useRef(false);
  if (deviceRef.current === null) deviceRef.current = getPlayerDeviceId();

  const apply = useCallback(
    async (command: PlayerCommand): Promise<ApplyOutcome> => {
      switch (command.action) {
        case 'play': {
          const request = await api.resolvePlay(command);
          await store.start(request);
          return { ok: true };
        }
        case 'pause':
          await store.pause();
          return { ok: true };
        case 'resume':
          await store.resume();
          return { ok: true };
        case 'seek':
          await store.seek(Math.max(0, (command.positionSeconds ?? 0) * 1000));
          return { ok: true };
        case 'next_chapter':
          await store.nextChapter();
          return { ok: true };
        case 'prev_chapter':
          await store.previousChapter();
          return { ok: true };
        case 'set_speed':
          await store.setRate(command.rate ?? 1);
          return { ok: true };
        default:
          return { ok: false, result: { error: 'unsupported_action' } };
      }
    },
    [api, store],
  );

  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;

    const schedule = () => {
      if (!cancelled) timer = setTimeout(() => void tick(), pollMs);
    };

    const tick = async () => {
      if (cancelled) return;
      if (typeof navigator !== 'undefined' && navigator.onLine === false) {
        schedule();
        return;
      }
      if (inFlight.current) {
        schedule();
        return;
      }
      inFlight.current = true;
      try {
        const commands = await api.pending(afterId.current);
        for (const command of commands) {
          afterId.current = command.id;
          if (seen.current.has(command.id)) continue;
          seen.current.add(command.id);
          if (seen.current.size > MAX_SEEN_COMMANDS) {
            for (const id of [...seen.current].slice(0, MAX_SEEN_COMMANDS / 2)) {
              seen.current.delete(id);
            }
          }

          const expiresAt = parseServerTimestamp(command.expiresAt);
          if (Number.isFinite(expiresAt) && expiresAt < now()) continue;

          try {
            const outcome = await apply(command);
            await api.ack(
              command.id,
              outcome.ok ? 'applied' : 'failed',
              outcome.result,
            );
            if (outcome.ok) {
              // A transport command may have changed the native player from a
              // surface with no loaded book (for example the library list).
              // Publish the resulting position/status immediately instead of
              // waiting for a book to be opened on this screen.
              reportAfterCommand.current = true;
              reportNow.current?.(true);
            }
          } catch (error) {
            await api
              .ack(command.id, 'failed', {
                error: isAutoplayBlocked(error) ? 'autoplay_blocked' : 'apply_failed',
              })
              .catch(() => undefined);
          }
        }
      } catch {
        // Offline/unpaired: retry on the next tick without disturbing playback.
      } finally {
        inFlight.current = false;
        schedule();
      }
    };

    void tick();
    return () => {
      cancelled = true;
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [api, apply, enabled, now, pollMs]);

  useEffect(() => {
    if (!enabled) return;

    const report = (force = false) => {
      const snapshot = store.getSnapshot();
      const request = store.getRequest();
      const assetId = request?.assetId ?? request?.mediaId ?? null;
      // A player-less surface normally reports `idle` so a chat heartbeat
      // cannot overwrite a native player. Right after a transport command,
      // though, the store mirrors the native player and its real paused/playing
      // state must be published.
      const status = reportAfterCommand.current
        ? snapshot.isPlaying || snapshot.status === 'buffering'
          ? 'playing'
          : snapshot.status === 'idle'
            ? 'idle'
            : 'paused'
        : statusFor(
            snapshot.isPlaying,
            snapshot.status,
            Boolean(request),
          );
      const at = now();
      const key = `${status}|${assetId ?? ''}`;
      const changed = key !== lastReportKey.current;
      if (!force && !changed && at - lastReportAt.current < reportThrottleMs) {
        return;
      }
      lastReportAt.current = at;
      lastReportKey.current = key;

      // A player-less surface (the chat page) only refreshes the heartbeat: it
      // must not reset a native player's book, status, or position. The
      // exception is the report right after applying a transport command: the
      // store then mirrors the native player, so its position must be published
      // or the core keeps showing the pre-command position.
      if (!request) {
        const publishState = reportAfterCommand.current;
        reportAfterCommand.current = false;
        void api
          .putState({
            deviceId: deviceRef.current,
            ...(publishState
              ? {
                  positionSeconds: Math.max(0, store.getPosition()) / 1000,
                  status,
                }
              : {}),
          })
          .catch(() => undefined);
        return;
      }

      reportAfterCommand.current = false;
      const chapterId =
        store.getChapters()[store.getChapterIndex()]?.id ?? undefined;
      void api
        .putState({
          workId: request.workId ?? null,
          assetId,
          positionSeconds: Math.max(0, store.getPosition()) / 1000,
          status,
          rate: snapshot.rate || 1,
          volume: 1,
          deviceId: deviceRef.current,
          ...(chapterId ? { chapterId } : {}),
        })
        .catch(() => undefined);
    };

    reportNow.current = report;
    const unsubscribe = store.subscribe(() => report(false));
    report(true);
    const timer = setInterval(() => report(true), heartbeatMs);
    return () => {
      unsubscribe();
      clearInterval(timer);
      reportNow.current = null;
    };
  }, [api, enabled, heartbeatMs, now, reportThrottleMs, store]);

  return null;
}
