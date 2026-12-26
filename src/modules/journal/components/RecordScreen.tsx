'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import {
  SegmentRecorder,
  defaultRecorderFactory,
  type RecorderFactory,
} from '@/modules/journal/lib/capture';
import { promptForDate } from '@/modules/journal/lib/prompts';
import { JournalUploader, type JournalUploadApi } from '@/modules/journal/lib/uploader';
import type { JournalVault } from '@/modules/journal/lib/vault';
import { getOrCreateJournalDeviceId, selectJournalVault } from '@/modules/journal/lib/vault-facade';
import { JournalApi } from '@/modules/journal/lib/api';
import { attachLiveTap, type LiveTapHandle } from '@/modules/journal/lib/liveTap';
import {
  LIVE_BUBBLE_ASK_TIMEOUT_MS,
  LiveBubbleGate,
  defaultAskServer,
  defaultTranscribeChunk,
  clearPendingBubbles,
  enqueuePendingBubbles,
  flushPendingLiveBubbles,
  type BubbleRequest,
  type LiveBubble,
  type LiveBubbleServerReply,
} from '@/modules/journal/lib/liveBubble';
import {
  readLiveHelperEnabled,
  writeLiveHelperEnabled,
} from '@/modules/journal/lib/vault-facade';
import { BubbleOverlay } from './BubbleOverlay';
import type {
  JournalLiveBubbleInput,
  SealedSegment,
} from '@/modules/journal/lib/types';

type Phase =
  | 'idle'
  | 'recording'
  | 'paused'
  | 'interrupted'
  | 'shortPrompt'
  | 'doneSheet'
  | 'saved';

export interface RecordScreenProps {
  vault?: JournalVault;
  api?: JournalUploadApi;
  recorderFactory?: RecorderFactory;
  /** Omit in production (real navigator). Pass `undefined` explicitly to simulate a non-secure context. */
  getUserMedia?: ((constraints: MediaStreamConstraints) => Promise<MediaStream>) | undefined;
  isSecureContext?: boolean;
  /** Millisecond clock; injected in tests alongside the fake recorder. */
  now?: () => number;
  deviceId?: string;
  sessionId?: string;
  /** Fire-and-forget sync hook after save; defaults to the uploader. */
  syncSession?: (sessionId: string) => Promise<unknown>;
  onSaved?: (sessionId: string) => void;
  /** Initial live-helper preference; omit to read the remembered opt-in. */
  liveHelperEnabled?: boolean;
  /** Host-Whisper transcription for tap chunks; omit for the real client. */
  transcribeChunk?: (wav: Blob) => Promise<string>;
  /** Bubble endpoint caller; omit for the real device-authed client. */
  askServer?: (req: BubbleRequest) => Promise<LiveBubbleServerReply>;
  /** Tap factory seam (tests); defaults to `attachLiveTap`. */
  attachLiveTap?: (stream: MediaStream, opts: Parameters<typeof attachLiveTap>[1]) => LiveTapHandle;
  /** Engaged/pinned bubble persistence at stop; defaults to `JournalApi`. */
  postLiveBubbles?: (entryId: string, bubbles: JournalLiveBubbleInput[]) => Promise<unknown>;
}

const SHORT_RECORDING_SEC = 10;

function formatElapsed(ms: number): string {
  const totalSec = Math.max(0, Math.floor(ms / 1000));
  const minutes = Math.floor(totalSec / 60);
  const seconds = totalSec % 60;
  return `${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`;
}

function newSessionId(): string {
  if (typeof globalThis.crypto?.randomUUID === 'function') {
    return globalThis.crypto.randomUUID();
  }
  return `journal-${Date.now()}`;
}

interface WakeLockHandle {
  release: () => Promise<void> | void;
}

export function RecordScreen(props: RecordScreenProps) {
  const nowRef = useRef(props.now ?? (() => Date.now()));

  const [vault] = useState<JournalVault>(() => props.vault ?? selectJournalVault());
  const recorderFactoryRef = useRef<RecorderFactory>(
    props.recorderFactory ?? defaultRecorderFactory,
  );

  const hasInjectedGetUserMedia = Object.prototype.hasOwnProperty.call(props, 'getUserMedia');
  const [defaultGetUserMedia] = useState<
    ((constraints: MediaStreamConstraints) => Promise<MediaStream>) | undefined
  >(() => {
    if (typeof navigator !== 'undefined' && typeof navigator.mediaDevices?.getUserMedia === 'function') {
      return navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
    }
    return undefined;
  });
  const getUserMediaFn = hasInjectedGetUserMedia ? props.getUserMedia : defaultGetUserMedia;

  const secureContext =
    props.isSecureContext ??
    (typeof window !== 'undefined' ? window.isSecureContext : false);
  const secureOk = secureContext !== false && typeof getUserMediaFn === 'function';

  const [phase, setPhase] = useState<Phase>('idle');
  const phaseRef = useRef<Phase>('idle');
  const transition = useCallback((next: Phase) => {
    phaseRef.current = next;
    setPhase(next);
  }, []);

  const [covered, setCovered] = useState(false);
  const [promptDismissed, setPromptDismissed] = useState(false);
  const [prompt] = useState(() => promptForDate(new Date((props.now ?? Date.now)())));
  const [elapsedMs, setElapsedMs] = useState(0);
  const [energy, setEnergy] = useState<number | null>(null);
  const [mood, setMood] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  // Live helper (spec §7.4): factory default OFF, remembered opt-in in
  // `journal_live_helper`. OFF means no tap is ever attached, so no PCM
  // leaves the device and no live request is opened.
  const [liveEnabled, setLiveEnabled] = useState<boolean>(
    () => props.liveHelperEnabled ?? readLiveHelperEnabled(),
  );
  const liveEnabledRef = useRef(liveEnabled);
  const [bubbles, setBubbles] = useState<LiveBubble[]>([]);
  const [bubblesPaused, setBubblesPaused] = useState(false);
  const [silenceWarning, setSilenceWarning] = useState(false);
  const liveGateRef = useRef<LiveBubbleGate | null>(null);
  const liveTapRef = useRef<LiveTapHandle | null>(null);
  const liveGenRef = useRef(0);
  const lastSpeechAtRef = useRef<number | null>(null);
  /** Session the gate was last reset for; a new session always resets it. */
  const liveGateSessionRef = useRef<string | null>(null);
  /** Engaged/pinned harvest taken at stop; POSTed only after sync creates the entry. */
  const pendingHarvestRef = useRef<JournalLiveBubbleInput[] | null>(null);
  /** True once this take's harvest is already in the durable pending queue. */
  const harvestQueuedRef = useRef(false);

  const videoRef = useRef<HTMLVideoElement | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const recorderRef = useRef<SegmentRecorder | null>(null);
  const sessionIdRef = useRef<string | null>(null);
  const discardRef = useRef(false);
  const wakeLockRef = useRef<WakeLockHandle | null>(null);
  const startedAtRef = useRef(0);
  const pausedAccumRef = useRef(0);
  const pauseStartedAtRef = useRef<number | null>(null);

  const frozenElapsedRef = useRef(0);

  const elapsedNow = useCallback((): number => {
    if (phaseRef.current === 'recording') {
      return nowRef.current() - startedAtRef.current - pausedAccumRef.current;
    }
    if (phaseRef.current === 'paused' || phaseRef.current === 'interrupted') {
      const until = pauseStartedAtRef.current ?? nowRef.current();
      return until - startedAtRef.current - pausedAccumRef.current;
    }
    return frozenElapsedRef.current;
  }, []);

  const releaseWakeLock = useCallback(async () => {
    try {
      await wakeLockRef.current?.release();
    } catch {
      // Already released by the browser.
    }
    wakeLockRef.current = null;
  }, []);

  const acquireWakeLock = useCallback(async () => {
    try {
      const nav = navigator as Navigator & {
        wakeLock?: { request: (type: string) => Promise<WakeLockHandle> };
      };
      if (nav.wakeLock) wakeLockRef.current = await nav.wakeLock.request('screen');
    } catch {
      // Wake lock is a nicety; recording continues without it.
    }
  }, []);

  const stopStreamTracks = useCallback(() => {
    try {
      streamRef.current?.getTracks().forEach((track) => track.stop());
    } catch {
      // Stream already ended.
    }
    streamRef.current = null;
    if (videoRef.current) videoRef.current.srcObject = null;
  }, []);

  /** Detach the tap and invalidate in-flight work (generation counter). */
  const detachLive = useCallback(() => {
    liveGenRef.current += 1;
    try {
      liveTapRef.current?.detach();
    } catch {
      // Tap already detached.
    }
    liveTapRef.current = null;
    liveGateRef.current?.setEnabled(false);
  }, []);

  const handleLiveChunk = async (wav: Blob, gen: number): Promise<void> => {
    const gate = liveGateRef.current;
    if (!gate || gen !== liveGenRef.current || !liveEnabledRef.current) return;
    const chunkMs = Math.max(0, (wav.size - 44) / 32);
    gate.noteSpeechDuration(chunkMs);
    lastSpeechAtRef.current = nowRef.current();
    let text: string;
    try {
      const transcribe = props.transcribeChunk ?? defaultTranscribeChunk;
      text = await transcribe(wav);
    } catch {
      return;
    }
    if (gen !== liveGenRef.current || !liveEnabledRef.current) return;
    gate.noteEngagement(chunkMs);
    const bubble = await gate.consider(text);
    if (!bubble || gen !== liveGenRef.current || !liveEnabledRef.current) return;
    setBubbles((prev) => [...prev, bubble]);
  };

  const attachLive = (stream: MediaStream): void => {
    if (liveTapRef.current) return;
    const gate =
      liveGateRef.current ??
      new LiveBubbleGate({
        now: nowRef.current,
        transcribeChunk: props.transcribeChunk ?? defaultTranscribeChunk,
        askServer: async (req: BubbleRequest) => {
          const ask =
            props.askServer ??
            ((r: BubbleRequest) => defaultAskServer(sessionIdRef.current ?? undefined, r));
          let timeoutId: ReturnType<typeof setTimeout> | undefined;
          try {
            const reply = await Promise.race([
              Promise.resolve(ask(req)),
              new Promise<never>((_resolve, reject) => {
                timeoutId = setTimeout(
                  () => reject(new Error('live-bubble timeout')),
                  LIVE_BUBBLE_ASK_TIMEOUT_MS,
                );
              }),
            ]);
            setBubblesPaused(false);
            return reply;
          } catch (err) {
            // Unreachable/slow server (>15s): degrade silently to record-only.
            setBubblesPaused(true);
            throw err;
          } finally {
            if (timeoutId !== undefined) clearTimeout(timeoutId);
          }
        },
      });
    liveGateRef.current = gate;
    // A new recording session always starts from a clean gate (history,
    // counts, mutes, transcript tail, session clock) — including when the
    // helper is toggled ON mid-take in a later take. Re-attaching within
    // the same session (off→on toggle) keeps the gate state.
    const gateSessionId = sessionIdRef.current;
    if (liveGateSessionRef.current !== gateSessionId) {
      gate.reset();
      liveGateSessionRef.current = gateSessionId;
    }
    gate.setEnabled(true);
    const gen = ++liveGenRef.current;
    lastSpeechAtRef.current = nowRef.current();
    try {
      const factory = props.attachLiveTap ?? attachLiveTap;
      liveTapRef.current = factory(stream, {
        now: nowRef.current,
        onActivity: (speaking, atMs) => {
          if (gen !== liveGenRef.current) return;
          if (speaking) {
            lastSpeechAtRef.current = atMs;
            gate.noteSpeech();
          } else {
            gate.noteSpeechEnded();
            const held = gate.flushHeld();
            if (held && liveEnabledRef.current) {
              setBubbles((prev) => [...prev, held]);
            }
          }
        },
        onChunk: (wav) => {
          void handleLiveChunk(wav, gen);
        },
      });
    } catch {
      liveTapRef.current = null;
      setBubblesPaused(true);
    }
  };

  const handleToggleLive = (next: boolean): void => {
    setLiveEnabled(next);
    liveEnabledRef.current = next;
    writeLiveHelperEnabled(next);
    if (!next) {
      detachLive();
      return;
    }
    setBubblesPaused(false);
    if (
      (phaseRef.current === 'recording' || phaseRef.current === 'paused') &&
      streamRef.current
    ) {
      attachLive(streamRef.current);
    }
  };

  /**
   * Harvest engaged+pinned pairs at stop and persist them immediately in
   * the durable pending-bubbles queue keyed by entry id (no network: the
   * server entry does not exist yet, so the POST happens later — in
   * `handleSaveEntry` after sync creates it, or in the journal-list drain
   * after its background `syncAll`). Persisting at stop means navigating
   * away from the Done sheet without tapping Save entry cannot lose the
   * harvest. Ignored bubble text is never harvested.
   */
  const harvestLiveBubbles = async (): Promise<void> => {
    const gate = liveGateRef.current;
    if (!gate) return;
    const savable = gate.savableBubbles();
    if (savable.length === 0) return;
    const harvested: JournalLiveBubbleInput[] = savable.map((b) => ({
      category: b.category,
      text: b.text,
      engaged: b.engaged,
      pinned: b.pinned,
      shownAt: new Date(b.shownAt).toISOString(),
    }));
    pendingHarvestRef.current = harvested;
    const sessionId = sessionIdRef.current;
    if (!sessionId) return;
    // Never enqueue under an unverified fallback key: if the entry id
    // cannot be resolved, queueing under sessionId would wedge delivery
    // (the entry may be created under a distinct entryId, so the drain
    // would POST to a 404 forever, and the dedupe guard would suppress
    // the save-flow enqueue under the correct key). Leave the harvest
    // intact instead — `handleSaveEntry` recomputes the entry id and
    // enqueues there.
    let record: Awaited<ReturnType<JournalVault['getSession']>>;
    try {
      record = await vault.getSession(sessionId);
    } catch (err) {
      console.error(
        'journal: could not resolve entry id at stop; live bubbles left unqueued for save-flow enqueue',
        err,
      );
      return;
    }
    if (!record) {
      console.error(
        'journal: no vault session found at stop; live bubbles left unqueued for save-flow enqueue',
      );
      return;
    }
    enqueuePendingBubbles(record.entryId ?? sessionId, harvested);
    harvestQueuedRef.current = true;
    pendingHarvestRef.current = null;
  };

  const acquireStream = useCallback(
    async (cameraCovered: boolean): Promise<MediaStream | null> => {
      const gum = getUserMediaFn;
      if (!gum) return null;
      const constraints: MediaStreamConstraints = cameraCovered
        ? { audio: true, video: false }
        : {
            audio: true,
            video: {
              facingMode: 'user',
              width: { ideal: 720 },
              frameRate: { ideal: 24 },
            },
          };
      const stream = await gum(constraints);
      streamRef.current = stream;
      if (videoRef.current) {
        try {
          videoRef.current.srcObject = stream;
        } catch {
          // Preview attachment is best-effort in odd embeddings.
        }
      }
      return stream;
    },
    [getUserMediaFn],
  );

  // Initial preview stream (secure contexts only).
  useEffect(() => {
    if (!secureOk) return;
    let cancelled = false;
    (async () => {
      try {
        const stream = await acquireStream(false);
        if (cancelled && stream) {
          stream.getTracks().forEach((track) => track.stop());
        }
      } catch {
        if (!cancelled) {
          setError('Camera or microphone permission was denied. Recording needs both — audio even when the camera is covered.');
        }
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [secureOk]);

  // Elapsed timer while a take is live.
  useEffect(() => {
    if (phase !== 'recording' && phase !== 'paused' && phase !== 'interrupted') return;
    const tick = () => {
      const now = nowRef.current();
      if (phaseRef.current === 'recording') {
        setElapsedMs(now - startedAtRef.current - pausedAccumRef.current);
      } else {
        const until = pauseStartedAtRef.current ?? now;
        setElapsedMs(until - startedAtRef.current - pausedAccumRef.current);
      }
      // 60s silence warning (spec §5): gentle text only, no alarm. Only
      // meaningful while the tap is attached; OFF never attaches it.
      const lastSpeech = lastSpeechAtRef.current;
      setSilenceWarning(
        phaseRef.current === 'recording' &&
          liveTapRef.current !== null &&
          lastSpeech !== null &&
          now - lastSpeech > 60_000,
      );
    };
    tick();
    const timer = setInterval(tick, 250);
    return () => clearInterval(timer);
  }, [phase]);

  // Interruption sheet when the page is hidden mid-take.
  useEffect(() => {
    const onVisibility = () => {
      if (
        typeof document !== 'undefined' &&
        document.visibilityState === 'hidden' &&
        (phaseRef.current === 'recording' || phaseRef.current === 'paused')
      ) {
        transition('interrupted');
      }
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => document.removeEventListener('visibilitychange', onVisibility);
  }, [transition]);

  // Unmount cleanup: seal nothing extra, stop tracks, release the wake lock.
  useEffect(() => {
    return () => {
      detachLive();
      void recorderRef.current?.stop().catch(() => undefined);
      recorderRef.current = null;
      stopStreamTracks();
      void releaseWakeLock();
    };
  }, [detachLive, releaseWakeLock, stopStreamTracks]);

  const handleToggleCover = async () => {
    if (phase === 'recording' || phase === 'paused' || phase === 'interrupted') return;
    const next = !covered;
    setCovered(next);
    setError(null);
    stopStreamTracks();
    try {
      await acquireStream(next);
    } catch {
      setError('Could not open the microphone/camera for that mode. Check permissions and try again.');
    }
  };

  const startRecording = async () => {
    if (phase !== 'idle' || busy) return;
    setBusy(true);
    setError(null);
    try {
      const stream = streamRef.current ?? (await acquireStream(covered));
      if (!stream) throw new Error('No media stream available');
      const sessionId = props.sessionId ?? newSessionId();
      const deviceId = props.deviceId ?? getOrCreateJournalDeviceId();
      const capturedAt = new Date(nowRef.current()).toISOString();
      const tzOffsetMin = -new Date(nowRef.current()).getTimezoneOffset();
      await vault.createSession({
        id: sessionId,
        deviceId,
        capturedAt,
        tzOffsetMin,
        modality: covered ? 'audio_only' : 'video',
        promptText: promptDismissed ? null : prompt,
        syncState: 'recording',
      });
      sessionIdRef.current = sessionId;
      discardRef.current = false;
      pendingHarvestRef.current = null;
      harvestQueuedRef.current = false;

      const recorder = new SegmentRecorder(stream, {
        sessionId,
        deviceId,
        recorderFactory: recorderFactoryRef.current,
        now: nowRef.current,
      });
      recorder.onSegment(async (seg: SealedSegment) => {
        if (discardRef.current) return;
        try {
          await vault.putSegment(sessionId, seg);
        } catch {
          // The stop() path re-puts every sealed segment before the Done sheet.
        }
      });
      recorderRef.current = recorder;
      recorder.start();
      // Live tap fans out from the recorder's own stream (no second
      // getUserMedia) — only when the remembered opt-in is ON.
      if (liveEnabledRef.current) {
        attachLive(recorder.getStream());
      }
      startedAtRef.current = nowRef.current();
      pausedAccumRef.current = 0;
      pauseStartedAtRef.current = null;
      setElapsedMs(0);
      transition('recording');
      await acquireWakeLock();
    } catch (err) {
      setError(
        err instanceof Error
          ? err.message
          : 'Could not start recording. Check camera/microphone permission.',
      );
    } finally {
      setBusy(false);
    }
  };

  const pauseRecording = () => {
    if (phaseRef.current !== 'recording') return;
    pauseStartedAtRef.current = nowRef.current();
    recorderRef.current?.pause();
    transition('paused');
  };

  const resumeRecording = () => {
    if (phaseRef.current !== 'paused') return;
    if (pauseStartedAtRef.current !== null) {
      pausedAccumRef.current += nowRef.current() - pauseStartedAtRef.current;
      pauseStartedAtRef.current = null;
    }
    recorderRef.current?.resume();
    transition('recording');
  };

  /** Seal the take into the vault. Returns false when discarded. */
  const sealTake = async (): Promise<boolean> => {
    detachLive();
    const recorder = recorderRef.current;
    const sessionId = sessionIdRef.current;
    recorderRef.current = null;
    await releaseWakeLock();
    if (!recorder || !sessionId) {
      // Recorder already sealed (e.g. handleStop sealed the take before the
      // short-recording prompt): a discard must still delete the session
      // from the vault rather than silently retaining it.
      if (!recorder && sessionId && discardRef.current) {
        await vault.deleteSession(sessionId);
      }
      return false;
    }
    const segments = await recorder.stop();
    if (discardRef.current) {
      await vault.deleteSession(sessionId);
      return false;
    }
    for (const seg of segments) {
      await vault.putSegment(sessionId, seg);
    }
    return true;
  };

  const resetTake = () => {
    detachLive();
    pendingHarvestRef.current = null;
    harvestQueuedRef.current = false;
    liveGateRef.current?.reset();
    setBubbles([]);
    setBubblesPaused(false);
    setSilenceWarning(false);
    lastSpeechAtRef.current = null;
    sessionIdRef.current = null;
    discardRef.current = false;
    startedAtRef.current = 0;
    pausedAccumRef.current = 0;
    pauseStartedAtRef.current = null;
    setElapsedMs(0);
    setEnergy(null);
    setMood(null);
    transition('idle');
  };

  const handleStop = async () => {
    if (busy) return;
    setBusy(true);
    try {
      const elapsed = elapsedNow();
      const kept = await sealTake();
      if (!kept) {
        resetTake();
        return;
      }
      await harvestLiveBubbles();
      frozenElapsedRef.current = elapsed;
      setElapsedMs(elapsed);
      if (elapsed < SHORT_RECORDING_SEC * 1000) {
        transition('shortPrompt');
      } else {
        transition('doneSheet');
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not save the recording on this device.');
    } finally {
      setBusy(false);
    }
  };

  const handleDiscard = async () => {
    discardRef.current = true;
    setBusy(true);
    // Capture the queue keys before the session is deleted: discard means
    // delete everything, so any harvest persisted at stop must be cleared
    // and never POSTed by a later drain. Keys are the session id plus the
    // entry id when known (a stop-time enqueue under entryId only happens
    // after a successful lookup, so a successful lookup here clears it;
    // if this lookup also fails, no entryId-keyed queue can exist from
    // this take and the session-key clear is harmless belt-and-braces).
    const discardSessionId = sessionIdRef.current;
    const discardKeys = new Set<string>();
    if (discardSessionId) {
      discardKeys.add(discardSessionId);
      try {
        const record = await vault.getSession(discardSessionId);
        if (record?.entryId) discardKeys.add(record.entryId);
      } catch {
        // Session-key clear above remains.
      }
    }
    try {
      await sealTake();
      // Belt and braces: discard always deletes the session when one
      // exists, including the already-sealed short-take path.
      const sessionId = sessionIdRef.current;
      if (sessionId) {
        await vault.deleteSession(sessionId).catch(() => undefined);
      }
    } catch {
      // Session deletion below still tombstones the seeded session.
      const sessionId = sessionIdRef.current;
      if (sessionId) {
        try {
          await vault.deleteSession(sessionId);
        } catch {
          // Nothing more to clean up.
        }
      }
    } finally {
      for (const key of discardKeys) clearPendingBubbles(key);
      setBusy(false);
      resetTake();
    }
  };

  const handleSavePartial = async () => {
    if (busy) return;
    setBusy(true);
    try {
      const elapsed = elapsedNow();
      const kept = await sealTake();
      if (!kept) {
        resetTake();
        return;
      }
      await harvestLiveBubbles();
      frozenElapsedRef.current = elapsed;
      setElapsedMs(elapsed);
      transition('doneSheet');
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not save the partial recording.');
    } finally {
      setBusy(false);
    }
  };

  const handleSaveEntry = async () => {
    const sessionId = sessionIdRef.current;
    if (!sessionId || busy) return;
    setBusy(true);
    setError(null);
    try {
      // Done-sheet metadata ONLY: durationSec is vault-maintained from
      // sealed segments and is never patched from the UI.
      await vault.updateSession(sessionId, {
        promptText: promptDismissed ? null : prompt,
        ...(energy !== null ? { energy1To10: energy } : {}),
        ...(mood !== null ? { mood1To5: mood } : {}),
        syncState: 'on_device',
      });
      transition('saved');
      props.onSaved?.(sessionId);
      // Sync FIRST: the uploader creates the server entry
      // (`createSession` with `entryId ?? id`), and engaged/pinned
      // bubbles can only POST once that entry exists. The harvest was
      // already persisted to the durable pending queue at stop (see
      // `harvestLiveBubbles`); only enqueue here when it was not, so the
      // same pairs are never queued twice. A failed POST stays queued
      // and is retried after the next successful sync for this entry.
      const record = await vault.getSession(sessionId).catch(() => null);
      const entryId = record?.entryId ?? sessionId;
      const harvest =
        pendingHarvestRef.current ??
        liveGateRef.current?.savableBubbles().map((b) => ({
          category: b.category,
          text: b.text,
          engaged: b.engaged,
          pinned: b.pinned,
          shownAt: new Date(b.shownAt).toISOString(),
        })) ??
        [];
      if (harvest.length > 0 && !harvestQueuedRef.current) {
        enqueuePendingBubbles(entryId, harvest);
        harvestQueuedRef.current = true;
      }
      pendingHarvestRef.current = null;
      let syncOk = true;
      try {
        const sync = props.syncSession;
        if (sync) {
          await sync(sessionId);
        } else {
          const api: JournalUploadApi = props.api ?? new JournalApi();
          await new JournalUploader({ vault, api }).syncSession(sessionId);
        }
      } catch (err) {
        syncOk = false;
        console.error(
          'journal: sync failed; live bubbles remain queued for retry',
          err,
        );
      }
      if (syncOk) {
        const post =
          props.postLiveBubbles ??
          ((id: string, bs: JournalLiveBubbleInput[]) =>
            new JournalApi().postLiveBubbles(id, bs));
        await flushPendingLiveBubbles(entryId, post);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not save this entry on this device.');
    } finally {
      setBusy(false);
    }
  };

  if (!secureOk) {
    return (
      <main className="mx-auto flex min-h-screen w-full max-w-xl flex-col items-center justify-center px-6 py-10 text-center">
        <span className="text-5xl" aria-hidden>
          🔒
        </span>
        <h1 className="mt-4 text-xl font-bold text-[var(--foreground)]">
          Recording needs a secure connection
        </h1>
        <p className="mt-2 max-w-md text-sm text-[var(--muted)]">
          Your camera and microphone are only available in a secure context. Open Potaeto over
          HTTPS (or on localhost) to record — this page was opened over plain HTTP, so recording is
          unavailable here. Nothing is recorded or lost.
        </p>
        <Link href="/journal" className="btn-secondary mt-6 px-5 py-2.5 text-sm">
          Back to journal
        </Link>
      </main>
    );
  }

  const recordingLive = phase === 'recording' || phase === 'paused' || phase === 'interrupted';

  return (
    <main className="mx-auto flex min-h-screen w-full max-w-xl flex-col px-4 py-6">
      {!promptDismissed && phase === 'idle' ? (
        <div className="mb-3 flex items-center justify-between gap-2 rounded-full border border-[var(--card-border)] bg-[var(--card)] px-4 py-2">
          <span className="text-sm text-[var(--foreground)]">{prompt}</span>
          <button
            type="button"
            aria-label="Dismiss prompt"
            onClick={() => setPromptDismissed(true)}
            className="text-[var(--muted)] hover:text-[var(--foreground)]"
          >
            ×
          </button>
        </div>
      ) : null}

      <div
        className={`relative overflow-hidden rounded-2xl border-2 bg-black ${
          phase === 'recording'
            ? 'border-red-500'
            : phase === 'paused' || phase === 'interrupted'
              ? 'border-amber-500'
              : 'border-[var(--card-border)]'
        }`}
      >
        {covered ? (
          <div className="flex aspect-video items-center justify-center text-center text-sm text-white/80">
            Camera covered — audio only
          </div>
        ) : (
          <video
            ref={videoRef}
            autoPlay
            muted
            playsInline
            className="aspect-video w-full object-cover"
            aria-label="Camera preview"
          />
        )}
      </div>

      <div className="mt-3 flex items-center justify-between">
        <span data-testid="elapsed" className="font-mono text-lg text-[var(--foreground)]">
          {formatElapsed(elapsedMs)}
        </span>
        <button
          type="button"
          aria-pressed={covered}
          disabled={recordingLive}
          onClick={() => void handleToggleCover()}
          className="btn-secondary px-3 py-1.5 text-xs disabled:opacity-50"
        >
          {covered ? 'Camera covered' : 'Cover camera'}
        </button>
        <button
          type="button"
          aria-pressed={liveEnabled}
          aria-label="Live helper"
          onClick={() => handleToggleLive(!liveEnabled)}
          className="btn-secondary px-3 py-1.5 text-xs"
        >
          Live helper: {liveEnabled ? 'On' : 'Off'}
        </button>
      </div>

      {!liveEnabled ? (
        <p className="mt-2 text-xs text-[var(--muted)]" role="status">
          Live listening off — recording only. When on, snippets of your transcript go to your
          configured LLM provider; audio stays on your server.
        </p>
      ) : null}
      {liveEnabled && bubblesPaused ? (
        <p className="mt-2 text-xs text-[var(--muted)]" role="status">
          Bubbles paused — recording continues unaffected.
        </p>
      ) : null}
      {silenceWarning ? (
        <p className="mt-2 text-xs text-[var(--muted)]" role="status">
          No speech detected for over a minute — still there?
        </p>
      ) : null}

      <BubbleOverlay
        bubbles={bubbles}
        onDismiss={(bubble) => {
          liveGateRef.current?.noteIgnored(bubble as LiveBubble);
          setBubbles((prev) => prev.filter((b) => b !== (bubble as LiveBubble)));
        }}
        onPin={(bubble) => {
          liveGateRef.current?.notePinned(bubble as LiveBubble);
          setBubbles((prev) => [...prev]);
        }}
        onMuteCategory={(category) => {
          liveGateRef.current?.muteCategory(category);
          setBubbles((prev) => prev.filter((b) => b.category !== category));
        }}
      />

      {error ? (
        <p role="alert" className="mt-3 rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2 text-sm text-red-700 dark:text-red-300">
          {error}
        </p>
      ) : null}

      {phase === 'idle' ? (
        <button
          type="button"
          onClick={() => void startRecording()}
          disabled={busy}
          className="btn-primary mt-6 px-8 py-3.5 text-base"
        >
          Record
        </button>
      ) : null}

      {recordingLive ? (
        <div className="mt-6 flex items-center justify-center gap-3">
          {phase === 'paused' ? (
            <button type="button" onClick={resumeRecording} className="btn-secondary px-6 py-3 text-sm">
              Resume
            </button>
          ) : (
            <button
              type="button"
              onClick={pauseRecording}
              disabled={phase === 'interrupted'}
              className="btn-secondary px-6 py-3 text-sm disabled:opacity-50"
            >
              Pause
            </button>
          )}
          <button
            type="button"
            onClick={() => void handleStop()}
            disabled={busy}
            className="rounded-full bg-red-600 px-6 py-3 text-sm font-semibold text-white disabled:opacity-50"
          >
            Stop recording
          </button>
        </div>
      ) : null}

      {phase === 'interrupted' ? (
        <div className="mt-6 rounded-xl border border-[var(--card-border)] bg-[var(--card)] px-4 py-4" role="dialog" aria-label="Recording interrupted">
          <p className="text-sm font-semibold text-[var(--foreground)]">Recording interrupted</p>
          <p className="mt-1 text-sm text-[var(--muted)]">
            The page was hidden. Save what you recorded so far, discard it, or continue.
          </p>
          <div className="mt-3 flex flex-wrap gap-2">
            <button type="button" onClick={() => void handleSavePartial()} disabled={busy} className="btn-primary px-4 py-2 text-sm">
              Save partial
            </button>
            <button type="button" onClick={() => void handleDiscard()} disabled={busy} className="btn-secondary px-4 py-2 text-sm">
              Discard
            </button>
            <button
              type="button"
              onClick={() => transition(pauseStartedAtRef.current !== null ? 'paused' : 'recording')}
              className="btn-secondary px-4 py-2 text-sm"
            >
              Continue
            </button>
          </div>
        </div>
      ) : null}

      {phase === 'shortPrompt' ? (
        <div className="mt-6 rounded-xl border border-[var(--card-border)] bg-[var(--card)] px-4 py-4" role="dialog" aria-label="Short recording">
          <p className="text-sm font-semibold text-[var(--foreground)]">Discard this short recording?</p>
          <p className="mt-1 text-sm text-[var(--muted)]">
            It is under 10 seconds. Keep it, or discard it and record again.
          </p>
          <div className="mt-3 flex gap-2">
            <button type="button" onClick={() => void handleDiscard()} disabled={busy} className="btn-secondary px-4 py-2 text-sm">
              Discard
            </button>
            <button type="button" onClick={() => transition('doneSheet')} className="btn-primary px-4 py-2 text-sm">
              Keep
            </button>
          </div>
        </div>
      ) : null}

      {phase === 'doneSheet' ? (
        <div className="mt-6 rounded-xl border border-[var(--card-border)] bg-[var(--card)] px-4 py-4" role="dialog" aria-label="Done">
          <p className="text-sm font-semibold text-[var(--foreground)]">Done</p>
          <p className="mt-1 text-sm text-[var(--muted)]">
            Optional: how is your energy and mood right now? The entry is already saved on this
            device either way.
          </p>
          <div className="mt-4">
            <p className="text-xs font-medium text-[var(--muted)]">Energy 1–10</p>
            <div className="mt-1.5 flex flex-wrap gap-1.5">
              {[1, 2, 3, 4, 5, 6, 7, 8, 9, 10].map((value) => (
                <button
                  key={value}
                  type="button"
                  aria-label={`Energy ${value}`}
                  aria-pressed={energy === value}
                  onClick={() => setEnergy(energy === value ? null : value)}
                  className={`h-9 w-9 rounded-full border text-sm ${
                    energy === value
                      ? 'border-potato-500 bg-potato-500 font-semibold text-white'
                      : 'border-[var(--card-border)] text-[var(--foreground)]'
                  }`}
                >
                  {value}
                </button>
              ))}
            </div>
          </div>
          <div className="mt-4">
            <p className="text-xs font-medium text-[var(--muted)]">Mood 1–5</p>
            <div className="mt-1.5 flex flex-wrap gap-1.5">
              {[1, 2, 3, 4, 5].map((value) => (
                <button
                  key={value}
                  type="button"
                  aria-label={`Mood ${value}`}
                  aria-pressed={mood === value}
                  onClick={() => setMood(mood === value ? null : value)}
                  className={`h-9 w-9 rounded-full border text-sm ${
                    mood === value
                      ? 'border-potato-500 bg-potato-500 font-semibold text-white'
                      : 'border-[var(--card-border)] text-[var(--foreground)]'
                  }`}
                >
                  {value}
                </button>
              ))}
            </div>
          </div>
          <button
            type="button"
            onClick={() => void handleSaveEntry()}
            disabled={busy}
            className="btn-primary mt-5 w-full px-6 py-3 text-sm disabled:opacity-50"
          >
            Save entry
          </button>
        </div>
      ) : null}

      {phase === 'saved' ? (
        <div className="mt-6 text-center" role="status">
          <p className="text-sm font-semibold text-[var(--foreground)]">Saved on this device</p>
          <p className="mt-1 text-sm text-[var(--muted)]">
            It will sync to your server in the background when reachable.
          </p>
          <div className="mt-4 flex justify-center gap-3">
            <Link href="/journal" className="btn-primary px-5 py-2.5 text-sm">
              View journal
            </Link>
            <button type="button" onClick={resetTake} className="btn-secondary px-5 py-2.5 text-sm">
              Record another
            </button>
          </div>
        </div>
      ) : null}
    </main>
  );
}
