'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useServerBaseUrl } from '@/lib/core/useServerUrl';
import { createWearablesApi, isAnalysisPending, type WearablesApi } from '@/modules/wearables/lib/api';
import type {
  WearableCommand,
  WearableDailyRollup,
  WearableSessionAnalysis,
  WearableTrendMetric,
  WearablesOverview,
} from '@/modules/wearables/lib/types';
import {
  ANALYSIS_POLL_INTERVAL_MS,
  ANALYSIS_POLL_MAX_ATTEMPTS,
  addDaysISO,
  browserOffsetMinutesForDate,
  defaultDeviceId,
  errorMessage,
  groupVoiceNoteChains,
  isAbortError,
  isLivePending,
  isValidISODate,
  offsetMinutesFromTzName,
  offsetSuffix,
  sleepWithAbort,
  todayLocalISO,
  TREND_RANGES,
  useNowMs,
  type AnalysisState,
  type DailyState,
  type HourlyStream,
  type SeriesState,
  type TrendRange,
  type TrendState,
  type WearablesTabId,
} from './helpers';
import { FreshnessBanner } from './FreshnessBanner';
import { WearablesTabs } from './WearablesTabs';
import { TodayTab } from './TodayTab';
import { SessionsTab } from './SessionsTab';
import { VoiceNotesTab } from './VoiceNotesTab';
import { WatchTab } from './WatchTab';

export interface WearablesShellProps {
  api?: WearablesApi;
}

function parseTab(value: string | null): WearablesTabId {
  return value === 'today' || value === 'sessions' || value === 'notes' || value === 'watch'
    ? value
    : 'today';
}

export function WearablesShell({ api: injectedApi }: WearablesShellProps) {
  // Lightweight server-url hook: this route must not boot CoreProvider
  // (Dexie/SyncEngine). The wearables API authenticates via the persisted
  // device token in localStorage, which api.ts reads per request.
  const baseUrl = useServerBaseUrl();
  const api = useMemo(() => injectedApi ?? createWearablesApi(baseUrl), [injectedApi, baseUrl]);

  const [overview, setOverview] = useState<WearablesOverview | null>(null);
  const [selectedSessionId, setSelectedSessionId] = useState<string | null>(null);
  const [analysisState, setAnalysisState] = useState<AnalysisState>({ status: 'idle' });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [activeTab, setActiveTab] = useState<WearablesTabId>('today');

  const [pairCode, setPairCode] = useState<{ code: string; expiresAt: number } | null>(null);
  const [copiedPair, setCopiedPair] = useState(false);
  const [selectedDeviceId, setSelectedDeviceId] = useState<string>('');
  const [selectedDate, setSelectedDate] = useState<string>(() => todayLocalISO());
  const [dailyState, setDailyState] = useState<DailyState>({
    status: 'loading',
    days: [],
    message: null,
  });
  const [seriesState, setSeriesState] = useState<SeriesState>({
    status: 'loading',
    points: [],
    message: null,
  });
  const [seriesRetryEpoch, setSeriesRetryEpoch] = useState(0);
  const [hrSeriesState, setHrSeriesState] = useState<SeriesState>({
    status: 'loading',
    points: [],
    message: null,
  });
  const [hourlyStream, setHourlyStream] = useState<HourlyStream>('acc_mag');
  const [trendMetric, setTrendMetric] = useState<WearableTrendMetric>('sleep_tst_min');
  const [trendRange, setTrendRange] = useState<TrendRange>('30D');
  const [trendState, setTrendState] = useState<TrendState>({ status: 'loading', points: [] });
  const [trendRetryEpoch, setTrendRetryEpoch] = useState(0);
  const [promptText, setPromptText] = useState('How are energy levels right now?');
  const [promptOptionsRaw, setPromptOptionsRaw] = useState('Good, Focused, Tired, Snooze');
  const [actionStatus, setActionStatus] = useState<string | null>(null);
  const [audioStatus, setAudioStatus] = useState<string | null>(null);
  const [playingClipId, setPlayingClipId] = useState<string | null>(null);
  const [playingClipUrl, setPlayingClipUrl] = useState<string | null>(null);
  const [dispatching, setDispatching] = useState(false);
  const [analyzing, setAnalyzing] = useState(false);
  const nowMs = useNowMs(30_000);

  const overviewSeqRef = useRef(0);
  const dailySeqRef = useRef(0);
  // AbortController for the in-flight re-analyze/poll loop (202 path).
  const analysisAbortRef = useRef<AbortController | null>(null);
  const commandInFlightRef = useRef(false);
  const audioUrlRef = useRef<string | null>(null);
  // Bumped whenever Notes is left so in-flight clip fetches cannot attach
  // a stale URL/autoplay even if the user returns before they resolve.
  const audioRequestEpochRef = useRef(0);
  const overviewRef = useRef<WearablesOverview | null>(null);
  // Device/session values hydrated from the URL. They are only applied once
  // the overview arrives and can validate them, so an invalid `?session=`
  // never triggers an analysis fetch for a nonexistent session.
  const pendingUrlSelectionRef = useRef<{ device?: string; session?: string } | null>(null);
  const deviceRef = useRef(selectedDeviceId);
  const sessionRef = useRef<string | null>(selectedSessionId);
  const dateRef = useRef(selectedDate);
  const tabRef = useRef<WearablesTabId>(activeTab);
  useEffect(() => {
    deviceRef.current = selectedDeviceId;
    sessionRef.current = selectedSessionId;
    dateRef.current = selectedDate;
    tabRef.current = activeTab;
  });

  useEffect(() => {
    overviewRef.current = overview;
  }, [overview]);

  const clearActiveClip = useCallback(() => {
    audioRequestEpochRef.current += 1;
    if (audioUrlRef.current) {
      URL.revokeObjectURL(audioUrlRef.current);
      audioUrlRef.current = null;
    }
    setPlayingClipId(null);
    setPlayingClipUrl(null);
  }, []);

  const refresh = useCallback(async () => {
    const seq = ++overviewSeqRef.current;
    try {
      setError(null);
      const data = await api.getOverview();
      if (seq !== overviewSeqRef.current) return;
      setOverview(data);
    } catch (err) {
      if (seq !== overviewSeqRef.current) return;
      setError(errorMessage(err, 'Failed to load wearables data'));
    } finally {
      if (seq === overviewSeqRef.current) setLoading(false);
    }
  }, [api]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const loadDaily = useCallback(
    async (dateIso: string, signal?: AbortSignal) => {
      const seq = ++dailySeqRef.current;
      if (typeof api.getDaily !== 'function') {
        setDailyState({
          status: 'error',
          days: [],
          message: 'Daily summary endpoint is not available in this client.',
        });
        return;
      }
      setDailyState((current) =>
        current.status === 'ready' ? current : { status: 'loading', days: [], message: null },
      );
      let tz: string | undefined;
      try {
        tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
      } catch {
        tz = undefined;
      }
      try {
        // One widened fetch per load/retry: selected-29d..selected gives the
        // 30-day personal-baseline window (rings/medians/trends slice from it).
        const data = await api.getDaily(
          { from: addDaysISO(dateIso, -29), to: dateIso, ...(tz ? { tz } : {}) },
          signal ? { signal } : undefined,
        );
        if (seq !== dailySeqRef.current) return;
        setDailyState({ status: 'ready', days: data.days ?? [], message: null });
      } catch (err) {
        if (seq !== dailySeqRef.current || isAbortError(err)) return;
        setDailyState({
          status: 'error',
          days: [],
          message: errorMessage(err, 'Failed to load daily summary'),
        });
      }
    },
    [api],
  );

  useEffect(() => {
    const controller = new AbortController();
    void loadDaily(selectedDate, controller.signal);
    return () => controller.abort();
  }, [loadDaily, selectedDate]);

  const latestDay = useMemo<WearableDailyRollup | null>(() => {
    if (dailyState.status !== 'ready') return null;
    const sorted = [...dailyState.days].sort((a, b) => a.date.localeCompare(b.date));
    const exact = sorted.find((d) => d.date === selectedDate);
    if (exact) return exact;
    const before = sorted.filter((d) => d.date <= selectedDate);
    return before[before.length - 1] ?? null;
  }, [dailyState, selectedDate]);

  // Hourly movement for the timeline strip. Degrades to a sleep-window-only
  // strip when the series endpoint is unavailable or fails.
  useEffect(() => {
    if (dailyState.status !== 'ready') return;
    if (!latestDay) {
      setSeriesState({ status: 'unavailable', points: [], message: 'no daily row for this range' });
      return;
    }
    if (typeof api.getSeries !== 'function') {
      setSeriesState({
        status: 'unavailable',
        points: [],
        message: 'hourly series is not available in this client',
      });
      return;
    }
    const controller = new AbortController();
    let cancelled = false;
    setSeriesState({ status: 'loading', points: [], message: null });
    const offsetMinutes =
      offsetMinutesFromTzName(latestDay.tz_name) ?? browserOffsetMinutesForDate(latestDay.date);
    const suffix = offsetSuffix(offsetMinutes);
    api
      .getSeries(
        {
          stream: 'acc_mag',
          from: `${latestDay.date}T00:00:00${suffix}`,
          to: `${addDaysISO(latestDay.date, 1)}T00:00:00${suffix}`,
          bucket_s: 3600,
          max_points: 24,
        },
        { signal: controller.signal },
      )
      .then((data) => {
        if (!cancelled) {
          setSeriesState({ status: 'ready', points: data.points ?? data.series ?? [], message: null });
        }
      })
      .catch((err) => {
        if (!cancelled && !isAbortError(err)) {
          setSeriesState({
            status: 'error',
            points: [],
            message: errorMessage(err, 'Failed to load hourly movement'),
          });
        }
      });
    return () => {
      cancelled = true;
      controller.abort();
    };
    // seriesRetryEpoch in deps re-runs the fetch for the timeline Retry button.
  }, [api, dailyState.status, latestDay, seriesRetryEpoch]);

  // Hourly HR for the Accel|HR toggle: fetched lazily only when HR is
  // selected (bucket_s=300 means; the timeline averages them into hours).
  useEffect(() => {
    if (hourlyStream !== 'hr_bpm') return;
    if (dailyState.status !== 'ready') return;
    if (!latestDay) {
      setHrSeriesState({ status: 'unavailable', points: [], message: 'no daily row for this range' });
      return;
    }
    if (typeof api.getSeries !== 'function') {
      setHrSeriesState({
        status: 'unavailable',
        points: [],
        message: 'hourly series is not available in this client',
      });
      return;
    }
    const controller = new AbortController();
    let cancelled = false;
    setHrSeriesState({ status: 'loading', points: [], message: null });
    const offsetMinutes =
      offsetMinutesFromTzName(latestDay.tz_name) ?? browserOffsetMinutesForDate(latestDay.date);
    const suffix = offsetSuffix(offsetMinutes);
    api
      .getSeries(
        {
          stream: 'hr_bpm',
          from: `${latestDay.date}T00:00:00${suffix}`,
          to: `${addDaysISO(latestDay.date, 1)}T00:00:00${suffix}`,
          bucket_s: 300,
          max_points: 288,
        },
        { signal: controller.signal },
      )
      .then((data) => {
        if (!cancelled) {
          setHrSeriesState({
            status: 'ready',
            points: data.points ?? data.series ?? [],
            message: null,
          });
        }
      })
      .catch((err) => {
        if (!cancelled && !isAbortError(err)) {
          setHrSeriesState({
            status: 'error',
            points: [],
            message: errorMessage(err, 'Failed to load hourly heart rate'),
          });
        }
      });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [api, dailyState.status, latestDay, hourlyStream, seriesRetryEpoch]);

  // Trends: weeks=1/5/12 from the segmented control; the section slices
  // client-side to 7/30/84 calendar days. Mocks returning a single point
  // render the empty state (<2 non-null) rather than a broken chart.
  useEffect(() => {
    if (typeof api.getTrends !== 'function') {
      setTrendState({ status: 'error', points: [] });
      return;
    }
    const rangeDef = TREND_RANGES.find((r) => r.id === trendRange) ?? TREND_RANGES[1];
    const controller = new AbortController();
    let cancelled = false;
    setTrendState((current) =>
      current.status === 'ready' ? current : { status: 'loading', points: [] },
    );
    let tz: string | undefined;
    try {
      tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
    } catch {
      tz = undefined;
    }
    api
      .getTrends(
        { metric: trendMetric, weeks: rangeDef.weeks, ...(tz ? { tz } : {}) },
        { signal: controller.signal },
      )
      .then((data) => {
        if (!cancelled) {
          setTrendState({ status: 'ready', points: data.days ?? data.series ?? [] });
        }
      })
      .catch((err) => {
        if (!cancelled && !isAbortError(err)) {
          setTrendState({ status: 'error', points: [] });
        }
      });
    return () => {
      cancelled = true;
      controller.abort();
    };
    // trendRetryEpoch is reserved for a future manual trends retry affordance.
  }, [api, trendMetric, trendRange, trendRetryEpoch]);

  // --- URL state (?device=&session=&date=&tab=) ---------------------------
  // Initial hydration and auto-default normalization use replaceState so
  // landing on the page does not trap the Back button; deliberate user
  // selections push a history entry so Back/Forward restores them, and the
  // popstate listener below re-syncs state from the URL.
  const writeUrl = useCallback(
    (
      mode: 'push' | 'replace',
      next: { device?: string; session?: string | null; date?: string; tab?: WearablesTabId },
    ) => {
      if (typeof window === 'undefined') return;
      const params = new URLSearchParams();
      const device = next.device ?? deviceRef.current;
      const session = next.session !== undefined ? next.session : sessionRef.current;
      const date = next.date ?? dateRef.current;
      const tab = next.tab ?? tabRef.current;
      if (device) params.set('device', device);
      if (session) params.set('session', session);
      if (date && date !== todayLocalISO()) params.set('date', date);
      params.set('tab', tab);
      const query = params.toString();
      const url = `${window.location.pathname}${query ? `?${query}` : ''}`;
      if (mode === 'push') window.history.pushState(null, '', url);
      else window.history.replaceState(null, '', url);
    },
    [],
  );

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const date = params.get('date');
    if (date && isValidISODate(date)) {
      setSelectedDate(date > todayLocalISO() ? todayLocalISO() : date);
    }
    const device = params.get('device');
    const session = params.get('session');
    pendingUrlSelectionRef.current = {
      ...(device ? { device } : {}),
      ...(session ? { session } : {}),
    };
    const tab = parseTab(params.get('tab'));
    tabRef.current = tab;
    setActiveTab(tab);
  }, []);

  useEffect(() => {
    const onPopState = () => {
      const params = new URLSearchParams(window.location.search);
      const today = todayLocalISO();
      const date = params.get('date');
      setSelectedDate(date && isValidISODate(date) && date <= today ? date : today);
      const overviewNow = overviewRef.current;
      const device = params.get('device');
      setSelectedDeviceId(
        device && overviewNow?.devices.some((d) => d.id === device)
          ? device
          : overviewNow
            ? defaultDeviceId(overviewNow)
            : (device ?? ''),
      );
      const session = params.get('session');
      setSelectedSessionId(
        session && overviewNow?.sessions.some((s) => s.id === session)
          ? session
          : (overviewNow?.sessions[0]?.id ?? null),
      );
      const tab = parseTab(params.get('tab'));
      if (tab !== 'notes') clearActiveClip();
      tabRef.current = tab;
      setActiveTab(tab);
    };
    window.addEventListener('popstate', onPopState);
    return () => window.removeEventListener('popstate', onPopState);
  }, [clearActiveClip]);

  const selectDevice = useCallback(
    (deviceId: string) => {
      if (deviceId === deviceRef.current) return;
      deviceRef.current = deviceId;
      setSelectedDeviceId(deviceId);
      writeUrl('push', { device: deviceId });
    },
    [writeUrl],
  );
  const selectSession = useCallback(
    (sessionId: string) => {
      if (sessionId === sessionRef.current) return;
      sessionRef.current = sessionId;
      setSelectedSessionId(sessionId);
      writeUrl('push', { session: sessionId });
    },
    [writeUrl],
  );
  const selectDate = useCallback(
    (isoDate: string) => {
      if (!isValidISODate(isoDate)) return;
      const clamped = isoDate > todayLocalISO() ? todayLocalISO() : isoDate;
      if (clamped === dateRef.current) return;
      dateRef.current = clamped;
      setSelectedDate(clamped);
      writeUrl('push', { date: clamped });
    },
    [writeUrl],
  );
  const selectTab = useCallback(
    (tab: WearablesTabId) => {
      if (tab === tabRef.current) return;
      if (tabRef.current === 'notes') clearActiveClip();
      tabRef.current = tab;
      setActiveTab(tab);
      writeUrl('push', { tab });
    },
    [clearActiveClip, writeUrl],
  );

  // Keep default selections in sync with the latest overview without making
  // the overview fetch depend on the selection (which would refetch on every click).
  const urlNormalizedRef = useRef(false);
  useEffect(() => {
    if (!overview) return;
    const pendingUrlSelection = pendingUrlSelectionRef.current;
    pendingUrlSelectionRef.current = null;
    const resolvedDevice =
      pendingUrlSelection?.device &&
      overview.devices.some((d) => d.id === pendingUrlSelection.device)
        ? pendingUrlSelection.device
        : deviceRef.current && overview.devices.some((d) => d.id === deviceRef.current)
          ? deviceRef.current
          : defaultDeviceId(overview);
    const resolvedSession =
      pendingUrlSelection?.session &&
      overview.sessions.some((s) => s.id === pendingUrlSelection.session)
        ? pendingUrlSelection.session
        : sessionRef.current && overview.sessions.some((s) => s.id === sessionRef.current)
          ? sessionRef.current
          : (overview.sessions[0]?.id ?? null);
    setSelectedDeviceId(resolvedDevice);
    setSelectedSessionId(resolvedSession);
    // Once, after the first overview resolves the effective selection,
    // rewrite the URL with replaceState so invalid params (unknown
    // device/session, future date, unknown tab) are scrubbed without adding
    // a history entry. Deliberate user changes pushState from there on.
    if (!urlNormalizedRef.current) {
      urlNormalizedRef.current = true;
      writeUrl('replace', {
        device: resolvedDevice,
        session: resolvedSession,
        date: dateRef.current,
        tab: tabRef.current,
      });
    }
  }, [overview, writeUrl]);

  // Analysis is keyed by session id: the panel never renders a previous
  // session's payload under a newly selected session's header.
  useEffect(() => {
    if (!selectedSessionId) return;
    const sessionId = selectedSessionId;
    let cancelled = false;
    setAnalysisState({ status: 'loading', sessionId });
    api
      .getSessionAnalysis(sessionId)
      .then((data) => {
        // A stale-but-full GET payload (pending:true with series) is still
        // renderable data; only the 202 stub lacks a series entirely.
        if (!cancelled) setAnalysisState({ status: 'ready', sessionId, data });
      })
      .catch((err) => {
        if (!cancelled && !isAbortError(err)) {
          setAnalysisState({
            status: 'error',
            sessionId,
            message: errorMessage(err, 'Failed to load session analysis'),
          });
        }
      });
    return () => {
      cancelled = true;
      // Session switch (or unmount) also stops a 202 poll for the old session.
      analysisAbortRef.current?.abort();
    };
  }, [api, selectedSessionId]);

  // Poll only while a live pending command exists (and stop as soon as it is
  // acked/rejected/expired), and only while the tab is visible.
  const hasPendingCommand = overview?.commands.some((c) => isLivePending(c, nowMs)) ?? false;
  useEffect(() => {
    if (!hasPendingCommand) return;
    const timer = setInterval(() => {
      if (document.visibilityState !== 'visible') return;
      const current = overviewRef.current?.commands ?? [];
      if (!current.some((c) => isLivePending(c, Date.now()))) {
        clearInterval(timer);
        return;
      }
      void refresh();
    }, 25_000);
    const onVisibilityChange = () => {
      if (document.visibilityState === 'visible') void refresh();
    };
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => {
      clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, [hasPendingCommand, refresh]);

  // Pairing codes are valid for five minutes; stop showing one after it expires.
  useEffect(() => {
    if (!pairCode) return;
    const remaining = Math.max(0, pairCode.expiresAt - Date.now());
    const timer = setTimeout(() => setPairCode(null), remaining);
    return () => clearTimeout(timer);
  }, [pairCode]);

  // Object URLs are browser-owned memory: revoke the last one on unmount.
  useEffect(() => {
    return () => {
      if (audioUrlRef.current) {
        URL.revokeObjectURL(audioUrlRef.current);
        audioUrlRef.current = null;
      }
    };
  }, []);

  // Stop any pending analysis poll on unmount (session switches abort via
  // the analysis-load effect cleanup above).
  useEffect(() => {
    return () => {
      analysisAbortRef.current?.abort();
    };
  }, []);

  async function handleMintPairCode() {
    setActionStatus(null);
    try {
      const minted = await api.mintPairCode();
      setPairCode({ code: minted.code, expiresAt: Date.now() + minted.expires_sec * 1000 });
      setCopiedPair(false);
      setActionStatus('One-time pairing code generated (valid 5 min).');
    } catch (err) {
      setActionStatus(errorMessage(err, 'Failed to mint pairing code'));
    }
  }

  async function handleCopyPairing() {
    if (!pairCode) return;
    const snippet =
      pairingBaseUrl && pairingBaseUrl
        ? `./apps/wear/scripts/pair-watch.sh "${pairingBaseUrl}" "${pairCode.code}"`
        : pairCode.code;
    try {
      if (!navigator.clipboard?.writeText) throw new Error('clipboard unavailable');
      await navigator.clipboard.writeText(snippet);
      setCopiedPair(true);
      setActionStatus('Pairing command copied.');
    } catch {
      setCopiedPair(false);
      setActionStatus('Copy unavailable — select the pairing text manually.');
    }
  }

  async function dispatchCommand(
    run: () => Promise<WearableCommand>,
    describe: (command: WearableCommand) => string,
    fallbackError: string,
  ) {
    if (!selectedDeviceId) {
      setActionStatus('Select a wearable device first.');
      return;
    }
    if (commandInFlightRef.current) return;
    commandInFlightRef.current = true;
    setDispatching(true);
    setActionStatus(null);
    try {
      const command = await run();
      setActionStatus(describe(command));
      await refresh();
    } catch (err) {
      setActionStatus(errorMessage(err, fallbackError));
    } finally {
      commandInFlightRef.current = false;
      setDispatching(false);
    }
  }

  function handleSendHaptic(patternId: string) {
    return dispatchCommand(
      () =>
        api.sendCommand({
          device_id: selectedDeviceId,
          action: 'haptic_pattern',
          parameters: { pattern_id: patternId },
          ttl_sec: 120,
        }),
      (cmd) => `Queued ${patternId} (${cmd.id}); delivered on the watch\u2019s next sync.`,
      'Haptic command failed',
    );
  }

  function handleSendPrompt() {
    const text = promptText.trim();
    if (!text) {
      setActionStatus('Enter prompt text before sending.');
      return Promise.resolve();
    }
    const options = promptOptionsRaw
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean)
      .slice(0, 4);
    return dispatchCommand(
      () =>
        api.sendCommand({
          device_id: selectedDeviceId,
          action: 'show_prompt',
          parameters: {
            text,
            options: options.length > 0 ? options : ['Ack', 'Snooze'],
          },
          ttl_sec: 300,
        }),
      (cmd) => `Queued wrist prompt (${cmd.id}); delivered on the watch\u2019s next sync.`,
      'Prompt dispatch failed',
    );
  }

  async function handleReanalyze() {
    if (!selectedSessionId || analyzing) return;
    const sessionId = selectedSessionId;
    // Keep the current session's data visible while recomputing.
    const previousData =
      analysisState.status === 'ready' && analysisState.sessionId === sessionId
        ? analysisState.data
        : analysisState.status === 'pending' && analysisState.sessionId === sessionId
          ? analysisState.previousData
          : null;
    analysisAbortRef.current?.abort();
    const controller = new AbortController();
    analysisAbortRef.current = controller;
    const isCurrent = () => !controller.signal.aborted && sessionRef.current === sessionId;
    setAnalyzing(true);
    setAnalysisState({ status: 'pending', sessionId, previousData });
    try {
      const result = await api.analyzeSession(sessionId, { signal: controller.signal });
      if (!isCurrent()) return;
      if (isAnalysisPending(result)) {
        // 202 async single-flight: poll GET /analysis until the compute
        // lands (pending/stale cleared), bounded to ~60s. The stub itself
        // is never stored as analysis data.
        let completed = false;
        let lastError: unknown = null;
        for (let attempt = 0; attempt < ANALYSIS_POLL_MAX_ATTEMPTS; attempt += 1) {
          await sleepWithAbort(ANALYSIS_POLL_INTERVAL_MS, controller.signal);
          if (!isCurrent()) return;
          let data: WearableSessionAnalysis;
          try {
            data = await api.getSessionAnalysis(sessionId, { signal: controller.signal });
          } catch (pollErr) {
            if (!isCurrent() || isAbortError(pollErr)) return;
            lastError = pollErr;
            // Rate-limited polls refill at ~the poll cadence; a 429 here is
            // transient, not terminal - keep polling within the bound.
            if ((pollErr as { status?: number })?.status === 429) continue;
            break;
          }
          if (!isCurrent()) return;
          if (!data.pending && !data.stale) {
            setAnalysisState({ status: 'ready', sessionId, data });
            completed = true;
            break;
          }
          // Still computing: a stale full payload (with series) may be
          // shown as the previous data; a series-less payload never is.
          if (data.series) {
            setAnalysisState({ status: 'pending', sessionId, previousData: data });
          }
        }
        if (!completed) {
          if (!isCurrent()) return;
          const message =
            lastError != null
              ? errorMessage(lastError, 'Re-analysis failed')
              : 'Analysis is still computing — please retry in a moment.';
          setAnalysisState((current) =>
            current.status !== 'idle' && current.sessionId === sessionId
              ? { status: 'error', sessionId, message }
              : current,
          );
          return;
        }
        await refresh();
        return;
      }
      // Full 200 analysis (range narrows the stub out).
      setAnalysisState((current) =>
        current.status !== 'idle' && current.sessionId === sessionId
          ? { status: 'ready', sessionId, data: result }
          : current,
      );
      await refresh();
    } catch (err) {
      if (!isCurrent() || isAbortError(err)) return;
      const message = errorMessage(err, 'Re-analysis failed');
      setAnalysisState((current) =>
        current.status !== 'idle' && current.sessionId === sessionId
          ? { status: 'error', sessionId, message }
          : current,
      );
    } finally {
      if (analysisAbortRef.current === controller) {
        analysisAbortRef.current = null;
        setAnalyzing(false);
      }
    }
  }

  async function handlePlayClip(clipId: string) {
    setActionStatus(null);
    setAudioStatus(null);
    const requestEpoch = audioRequestEpochRef.current;
    try {
      const blob = await api.fetchAudioBlob(clipId);
      if (requestEpoch !== audioRequestEpochRef.current || tabRef.current !== 'notes') return;
      const nextUrl = URL.createObjectURL(blob);
      const previousUrl = audioUrlRef.current;
      audioUrlRef.current = nextUrl;
      setPlayingClipId(clipId);
      setPlayingClipUrl(nextUrl);
      // Only revoke the old URL once the replacement exists.
      if (previousUrl) URL.revokeObjectURL(previousUrl);
    } catch (err) {
      if (audioUrlRef.current) {
        URL.revokeObjectURL(audioUrlRef.current);
        audioUrlRef.current = null;
      }
      setPlayingClipId(null);
      setPlayingClipUrl(null);
      const message = errorMessage(err, 'Audio playback error');
      setAudioStatus(message);
      setActionStatus(message);
    }
  }

  const inv = overview?.inventories.find((i) => i.device_id === selectedDeviceId);
  const analysisForSelected =
    analysisState.status !== 'idle' && analysisState.sessionId === selectedSessionId
      ? analysisState
      : null;
  // Same-origin production builds resolve to ''; the pairing hint must still
  // point at a reachable URL instead of a documentation address.
  const pairingBaseUrl =
    baseUrl || (typeof window !== 'undefined' ? window.location.origin : '');

  const pairingSnippet =
    pairCode && pairingBaseUrl
      ? `./apps/wear/scripts/pair-watch.sh "${pairingBaseUrl}" "${pairCode.code}"`
      : null;

  const pendingCommandCount =
    overview?.commands.filter((c) => isLivePending(c, nowMs)).length ?? 0;
  const notesCount = groupVoiceNoteChains(overview?.audio_clips ?? []).length;

  function handleRefreshAll() {
    void refresh();
    void loadDaily(selectedDate);
    setTrendRetryEpoch((epoch) => epoch + 1);
  }

  const configStatusLabel = (() => {
    const cfg = overview?.device_configs?.find((c) => c.device_id === selectedDeviceId);
    return cfg
      ? `Config v${cfg.applied_revision ?? '—'}/v${cfg.desired_revision} ${cfg.ack_status}`
      : null;
  })();

  return (
    <div className="space-y-6 wearables-touch">
      {error && (
        <div role="alert" className="card p-4 border-red-400/50 text-sm text-red-500 space-y-2">
          <p>{error}</p>
          <button
            type="button"
            onClick={handleRefreshAll}
            className="btn-secondary text-xs px-3 py-1.5"
          >
            Retry
          </button>
        </div>
      )}

      <FreshnessBanner
        lastSeenValues={overview?.devices.map((d) => d.last_seen) ?? []}
        inventoryUpdatedValues={
          inv
            ? [inv.updated_at]
            : (overview?.inventories.map((i) => i.updated_at) ?? [])
        }
        dailyComputedAt={latestDay?.computed_at ?? null}
        batteryPct={inv?.inventory.battery?.pct ?? null}
        configStatusLabel={configStatusLabel}
        onRefresh={handleRefreshAll}
      />

      <WearablesTabs
        active={activeTab}
        onSelect={selectTab}
        notesCount={notesCount}
        pendingCommandsCount={pendingCommandCount}
      />

      <div
        role="tabpanel"
        id="wearables-panel"
        aria-labelledby={`wearables-tab-${activeTab}`}
      >
        {activeTab === 'today' && (
          <TodayTab
            selectedDate={selectedDate}
            onSelectDate={selectDate}
            dailyState={dailyState}
            latestDay={latestDay}
            seriesState={seriesState}
            hrSeriesState={hrSeriesState}
            hourlyStream={hourlyStream}
            onHourlyStreamChange={setHourlyStream}
            onRetryDaily={() => void loadDaily(selectedDate)}
            onRetrySeries={() => setSeriesRetryEpoch((epoch) => epoch + 1)}
            trendState={trendState}
            metric={trendMetric}
            range={trendRange}
            onMetricChange={setTrendMetric}
            onRangeChange={setTrendRange}
          />
        )}
        {activeTab === 'sessions' && (
          <SessionsTab
            overview={overview}
            loading={loading}
            error={error}
            selectedSessionId={selectedSessionId}
            analysisForSelected={analysisForSelected}
            analyzing={analyzing}
            onSelectSession={selectSession}
            onReanalyze={handleReanalyze}
          />
        )}
        {activeTab === 'notes' && (
          <VoiceNotesTab
            overview={overview}
            loading={loading}
            error={error}
            playingClipId={playingClipId}
            playingClipUrl={playingClipUrl}
            onPlayClip={handlePlayClip}
            audioStatus={audioStatus}
          />
        )}
        {activeTab === 'watch' && (
          <WatchTab
            api={api}
            overview={overview}
            loading={loading}
            error={error}
            selectedDeviceId={selectedDeviceId}
            onSelectDevice={selectDevice}
            onRefresh={refresh}
            onConfigSaved={refresh}
            pairCode={pairCode}
            copiedPair={copiedPair}
            pairingSnippet={pairingSnippet}
            actionStatus={actionStatus}
            onMintPairCode={handleMintPairCode}
            onCopyPairing={handleCopyPairing}
            dispatching={dispatching}
            promptText={promptText}
            onPromptTextChange={setPromptText}
            promptOptionsRaw={promptOptionsRaw}
            onPromptOptionsChange={setPromptOptionsRaw}
            onSendHaptic={handleSendHaptic}
            onSendPrompt={handleSendPrompt}
          />
        )}
      </div>
    </div>
  );
}
