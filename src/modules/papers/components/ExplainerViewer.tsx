'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import Link from 'next/link';
import type { PapersApi } from '@/modules/papers/lib/api';
import {
  buildHostMessage,
  createBridgeRateLimiter,
  payloadText,
  validateArtifactMessage,
  type BridgeRateLimiter,
} from '@/modules/papers/lib/bridge';
import {
  ARTIFACT_SIZE_WARN_BYTES,
  BRIDGE_MAX_MESSAGES_PER_SEC,
  DEPTH_TIERS,
  formatDepthTier,
  type ArtifactMessage,
  type CalibrationVector,
  type DepthTier,
  type ExplainerInfo,
  type ExplainerViewToken,
  type PaperDetail,
  type PaperInsightItem,
  type PaperSummary,
} from '@/modules/papers/lib/types';
import { formatBytes, formatDateTime } from './PaperStatus';
import { isTauri, openExternalUrl } from '@/lib/native/platform';

const FOCUS =
  'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-potato-400 focus-visible:ring-offset-2 focus-visible:ring-offset-[var(--background)]';

const HANDSHAKE_TIMEOUT_MS = 8000;
const TOKEN_REFRESH_MARGIN_SEC = 30;

export interface ExplainerViewerProps {
  api: PapersApi;
  paper: PaperSummary;
  detail: PaperDetail;
  explainer: ExplainerInfo;
  calibration?: CalibrationVector | null;
  onRecalibrate?: () => void;
  onRegenerate?: () => void | Promise<void>;
  regenerating?: boolean;
  generateError?: string | null;
}

interface SelectionState {
  title: string;
  text: string;
  source: string | null;
  loading: boolean;
  error: string | null;
}

interface InsightDraft {
  text: string;
  analogyId: string | null;
  schemaTag: string | null;
  sectionId: string | null;
  payload: Record<string, unknown>;
}

interface SavedInsight {
  text: string;
  savedToMemory: boolean;
  schemaTag?: string | null;
}

type PanelTab = 'explain' | 'insights';

function parseDepthTier(raw: unknown): DepthTier | null {
  if (typeof raw !== 'string') return null;
  return (DEPTH_TIERS as readonly string[]).includes(raw) ? (raw as DepthTier) : null;
}

function appendPublicSuffix(filename: string): string {
  if (/[-_\s]public(?=\.[^.]+$|$)/i.test(filename)) return filename;
  return /\.html?$/i.test(filename)
    ? filename.replace(/(\.html?)$/i, '-public$1')
    : `${filename}-public`;
}

function triggerBlobDownload(blob: Blob, filename: string): boolean {
  try {
    if (typeof URL === 'undefined' || typeof URL.createObjectURL !== 'function') return false;
    const url = URL.createObjectURL(blob);
    if (!url) return false;
    const anchor = document.createElement('a');
    anchor.href = url;
    anchor.download = filename;
    anchor.rel = 'noopener';
    anchor.style.display = 'none';
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    window.setTimeout(() => {
      try {
        URL.revokeObjectURL(url);
      } catch {
        // ignore revoke failures
      }
    }, 1000);
    return true;
  } catch {
    return false;
  }
}

function readSavedState(key: string): Record<string, unknown> | null {
  if (typeof window === 'undefined') return null;
  try {
    const raw = window.sessionStorage.getItem(key);
    if (!raw) return null;
    const parsed: unknown = JSON.parse(raw);
    return typeof parsed === 'object' && parsed !== null && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : null;
  } catch {
    return null;
  }
}

function writeSavedState(key: string, value: Record<string, unknown>): void {
  if (typeof window === 'undefined') return;
  try {
    window.sessionStorage.setItem(key, JSON.stringify(value));
  } catch {
    // ignore quota / storage errors
  }
}

function currentTheme(): 'light' | 'dark' {
  if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
    try {
      return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
    } catch {
      return 'light';
    }
  }
  return 'light';
}

function currentReducedMotion(): boolean {
  if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
    try {
      return window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    } catch {
      return false;
    }
  }
  return false;
}

export function ExplainerViewer({
  api,
  paper,
  detail,
  explainer,
  calibration,
  onRecalibrate,
  onRegenerate,
  regenerating = false,
  generateError = null,
}: ExplainerViewerProps) {
  const iframeRef = useRef<HTMLIFrameElement | null>(null);
  const moreMenuRef = useRef<HTMLDivElement | null>(null);
  const moreButtonRef = useRef<HTMLButtonElement | null>(null);
  const warningButtonRef = useRef<HTMLButtonElement | null>(null);
  const panelToggleRef = useRef<HTMLButtonElement | null>(null);
  const panelCloseRef = useRef<HTMLButtonElement | null>(null);
  const cancelRegenRef = useRef<HTMLButtonElement | null>(null);
  const regenButtonRef = useRef<HTMLButtonElement | null>(null);
  const panelOpenedByToggleRef = useRef(false);
  const handshakeTimerRef = useRef<number | null>(null);
  const readyReceivedRef = useRef(false);
  const explainSeqRef = useRef(0);
  const stateKey = `potaeto:papers:state:${paper.id}:${explainer.explainerId}`;
  const savedStateRef = useRef<Record<string, unknown> | null>(null);
  if (savedStateRef.current === null) {
    savedStateRef.current = readSavedState(stateKey) ?? {};
  }

  const limiterRef = useRef<BridgeRateLimiter | null>(null);
  if (!limiterRef.current) {
    limiterRef.current = createBridgeRateLimiter(BRIDGE_MAX_MESSAGES_PER_SEC);
  }

  const vector = calibration ?? detail.calibration.vector;
  const calibrationRef = useRef<CalibrationVector | null>(vector ?? null);
  useEffect(() => {
    calibrationRef.current = vector ?? null;
  }, [vector]);

  const initialTier: DepthTier = vector?.depthTier ?? 'first_principles';
  const [activeTier, setActiveTier] = useState<DepthTier>(initialTier);
  const activeTierRef = useRef<DepthTier>(initialTier);
  useEffect(() => {
    const nextTier = vector?.depthTier ?? 'first_principles';
    setActiveTier(nextTier);
    activeTierRef.current = nextTier;
  }, [explainer.explainerId, vector?.depthTier]);

  const [viewToken, setViewToken] = useState<ExplainerViewToken | null>(null);
  const viewTokenRef = useRef<ExplainerViewToken | null>(null);
  useEffect(() => {
    viewTokenRef.current = viewToken;
  }, [viewToken]);
  const [tokenLoading, setTokenLoading] = useState(true);
  const [tokenError, setTokenError] = useState<string | null>(null);
  const [frameError, setFrameError] = useState<string | null>(null);
  const [sessionExpired, setSessionExpired] = useState(false);

  const [stripPersonal, setStripPersonal] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const [downloadError, setDownloadError] = useState<string | null>(null);
  const [downloadSuccess, setDownloadSuccess] = useState<string | null>(null);

  const [panelOpen, setPanelOpen] = useState(false);
  const [activeTab, setActiveTab] = useState<PanelTab>('explain');
  const [panelBadge, setPanelBadge] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const [focusMode, setFocusMode] = useState(false);

  const [selection, setSelection] = useState<SelectionState | null>(null);
  const [toast, setToast] = useState<string | null>(null);

  const [insightDraft, setInsightDraft] = useState<InsightDraft | null>(null);
  const [saveToMemory, setSaveToMemory] = useState(false);
  const [insightSaving, setInsightSaving] = useState(false);
  const [insightError, setInsightError] = useState<string | null>(null);
  const [savedInsight, setSavedInsight] = useState<SavedInsight | null>(null);
  const [insights, setInsights] = useState<PaperInsightItem[]>([]);
  const [insightsLoading, setInsightsLoading] = useState(false);
  const [insightsError, setInsightsError] = useState<string | null>(null);
  const insightsLoadedRef = useRef(false);

  const [telemetryNotice, setTelemetryNotice] = useState<string | null>(null);
  const [confirmRegenerate, setConfirmRegenerate] = useState(false);

  const clearHandshakeTimer = useCallback(() => {
    if (handshakeTimerRef.current !== null) {
      window.clearTimeout(handshakeTimerRef.current);
      handshakeTimerRef.current = null;
    }
  }, []);

  useEffect(() => {
    return () => clearHandshakeTimer();
  }, [clearHandshakeTimer]);

  const startHandshakeTimer = useCallback(() => {
    clearHandshakeTimer();
    setSessionExpired(false);
    // READY may arrive before the iframe's load event (the artifact posts it on
    // DOMContentLoaded). Never reset/re-arm the handshake after READY.
    if (readyReceivedRef.current) return;
    handshakeTimerRef.current = window.setTimeout(() => {
      if (!readyReceivedRef.current) {
        setSessionExpired(true);
      }
    }, HANDSHAKE_TIMEOUT_MS);
  }, [clearHandshakeTimer]);

  const postToIframe = useCallback(
    (type: Parameters<typeof buildHostMessage>[0], payload: Record<string, unknown>) => {
      const target = iframeRef.current?.contentWindow;
      if (!target) return;
      try {
        target.postMessage(buildHostMessage(type, payload), '*');
      } catch {
        // The frame may be navigating; the next load/READY retries.
      }
    },
    [],
  );

  const loadToken = useCallback(async () => {
    clearHandshakeTimer();
    readyReceivedRef.current = false;
    setSessionExpired(false);
    setTokenLoading(true);
    setTokenError(null);
    setFrameError(null);
    try {
      const minted = await api.getViewToken(paper.id, explainer.explainerId, false);
      if (!minted.url) {
        throw new Error('The server did not return a view URL for this explainer.');
      }
      setViewToken(minted);
    } catch (err) {
      setViewToken(null);
      setTokenError(
        err instanceof Error ? err.message : 'Could not load a secure view token.',
      );
    } finally {
      setTokenLoading(false);
    }
  }, [api, paper.id, explainer.explainerId, clearHandshakeTimer]);

  useEffect(() => {
    let cancelled = false;
    clearHandshakeTimer();
    readyReceivedRef.current = false;
    setSessionExpired(false);
    setTokenLoading(true);
    setTokenError(null);
    setFrameError(null);
    setViewToken(null);
    savedStateRef.current = readSavedState(stateKey) ?? {};
    insightsLoadedRef.current = false;
    setInsights([]);
    setInsightsError(null);
    void (async () => {
      try {
        const minted = await api.getViewToken(paper.id, explainer.explainerId, false);
        if (cancelled) return;
        if (!minted.url) {
          setTokenError('The server did not return a view URL for this explainer.');
          return;
        }
        setViewToken(minted);
      } catch (err) {
        if (cancelled) return;
        setTokenError(
          err instanceof Error ? err.message : 'Could not load a secure view token.',
        );
      } finally {
        if (!cancelled) setTokenLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [api, paper.id, explainer.explainerId, stateKey, clearHandshakeTimer]);

  // Refresh view token on visibilitychange/focus if near or past expiry.
  useEffect(() => {
    const checkExpiry = () => {
      if (typeof document !== 'undefined' && document.hidden) return;
      const expiresAt = viewTokenRef.current?.expiresAt;
      if (typeof expiresAt !== 'number' || !Number.isFinite(expiresAt)) return;
      const nowSec = Date.now() / 1000;
      if (nowSec >= expiresAt - TOKEN_REFRESH_MARGIN_SEC) {
        void loadToken();
      }
    };
    window.addEventListener('focus', checkExpiry);
    document.addEventListener('visibilitychange', checkExpiry);
    return () => {
      window.removeEventListener('focus', checkExpiry);
      document.removeEventListener('visibilitychange', checkExpiry);
    };
  }, [loadToken]);

  const loadInsights = useCallback(async () => {
    setInsightsLoading(true);
    setInsightsError(null);
    try {
      const items = await api.listInsights(paper.id);
      setInsights(items);
    } catch (err) {
      setInsightsError(
        err instanceof Error ? err.message : 'Could not load saved insights.',
      );
    } finally {
      // Mark the initial load as attempted even on failure so the auto-load
      // effect does not retry in a loop; explicit Refresh still retries.
      insightsLoadedRef.current = true;
      setInsightsLoading(false);
    }
  }, [api, paper.id]);

  useEffect(() => {
    if (panelOpen && activeTab === 'insights' && !insightsLoadedRef.current && !insightsLoading) {
      void loadInsights();
    }
  }, [panelOpen, activeTab, insightsLoading, loadInsights]);

  useEffect(() => {
    if (!toast) return undefined;
    const timer = window.setTimeout(() => setToast(null), 5000);
    return () => window.clearTimeout(timer);
  }, [toast]);

  // Focus management for panel open/close when triggered via the toggle button.
  useEffect(() => {
    if (panelOpen) {
      setPanelBadge(false);
      if (panelOpenedByToggleRef.current) {
        panelOpenedByToggleRef.current = false;
        panelCloseRef.current?.focus();
      }
    }
  }, [panelOpen]);

  // Focus management for regenerate confirm dialog.
  useEffect(() => {
    if (confirmRegenerate) {
      cancelRegenRef.current?.focus();
    }
  }, [confirmRegenerate]);

  // Close More popover on outside click / Escape, and handle Escape for dialog/panel/focus mode.
  useEffect(() => {
    const onPointerDown = (event: MouseEvent) => {
      if (!menuOpen) return;
      const target = event.target as Node | null;
      if (target && (moreMenuRef.current?.contains(target) || warningButtonRef.current?.contains(target))) {
        return;
      }
      setMenuOpen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      if (confirmRegenerate) {
        event.preventDefault();
        setConfirmRegenerate(false);
        moreButtonRef.current?.focus();
      } else if (menuOpen) {
        event.preventDefault();
        setMenuOpen(false);
        moreButtonRef.current?.focus();
      } else if (panelOpen) {
        event.preventDefault();
        setPanelOpen(false);
        panelToggleRef.current?.focus();
      } else if (focusMode) {
        event.preventDefault();
        setFocusMode(false);
      }
    };
    document.addEventListener('mousedown', onPointerDown);
    window.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('mousedown', onPointerDown);
      window.removeEventListener('keydown', onKeyDown);
    };
  }, [menuOpen, confirmRegenerate, panelOpen, focusMode]);

  const sendInitState = useCallback(() => {
    const currentVector = calibrationRef.current;
    const saved = savedStateRef.current;
    const hasSavedState = saved && Object.keys(saved).length > 0;
    postToIframe('INIT_STATE', {
      theme: currentTheme(),
      depthTier: activeTierRef.current,
      embedded: true,
      goal: currentVector?.goal ?? null,
      anchorDomains: currentVector?.anchorDomains ?? [],
      reducedMotion: currentReducedMotion(),
      ...(hasSavedState ? { savedState: saved } : {}),
    });
  }, [postToIframe]);

  const recordEvent = useCallback(
    (eventType: string, payload: Record<string, unknown>) => {
      void api
        .sendEvent(paper.id, {
          explainerId: explainer.explainerId,
          eventType,
          payload,
        })
        .then(() => {
          setTelemetryNotice(null);
        })
        .catch(() => {
          setTelemetryNotice('Some activity could not sync to the server.');
        });
    },
    [api, paper.id, explainer.explainerId],
  );

  // Window postMessage bridge: strict source + protocol + type + size + rate limit.
  useEffect(() => {
    const onMessage = (event: MessageEvent) => {
      const expectedSource = iframeRef.current?.contentWindow ?? null;
      const result = validateArtifactMessage(
        event.data,
        expectedSource,
        (event.source as MessageEventSource | null) ?? null,
      );
      if (!result.ok) return;
      if (!limiterRef.current) limiterRef.current = createBridgeRateLimiter();
      if (!limiterRef.current.allow()) return;
      const message: ArtifactMessage = result.message;
      const payload = message.payload ?? {};

      switch (message.type) {
        case 'READY': {
          readyReceivedRef.current = true;
          clearHandshakeTimer();
          setSessionExpired(false);
          sendInitState();
          break;
        }
        case 'EXPLAIN_SELECTION':
        case 'SELECTION_CHANGED': {
          const term =
            payloadText(payload, ['term', 'concept', 'concept_title', 'conceptTitle']) || null;
          const explicitTitle =
            payloadText(payload, [
              'title',
              'label',
              'term',
              'concept',
              'concept_title',
              'conceptTitle',
              'concept_id',
              'conceptId',
              'node_id',
              'nodeId',
              'kind',
            ]) || '';
          const selectedText =
            payloadText(payload, ['selected_text', 'selectedText', 'passage', 'quote']) || '';
          const body =
            payloadText(payload, [
              'explanation',
              'summary',
              'text',
              'selection',
              'content',
              'description',
              'snippet',
              'selected_text',
              'selectedText',
            ]) || '';
          const sectionId =
            payloadText(payload, ['section_id', 'sectionId']) || null;
          const payloadSource = payloadText(payload, ['source']) || null;
          const title =
            explicitTitle || (selectedText ? 'Selected passage' : 'Selected explanation');
          const fallbackText = body || selectedText || 'Selected in the explainer.';
          const queryText = selectedText || body || term || title;

          setSelection({
            title,
            text: fallbackText,
            source: payloadSource,
            loading: Boolean(queryText),
            error: null,
          });
          setActiveTab('explain');
          setPanelOpen(true);
          setPanelBadge(false);
          recordEvent('EXPLAIN_SELECTION', payload);

          if (queryText) {
            const seq = ++explainSeqRef.current;
            void (async () => {
              try {
                const explained = await api.explainSelection(paper.id, {
                  text: queryText,
                  term,
                  sectionId,
                  explainerId: explainer.explainerId,
                  depthTier: activeTierRef.current,
                });
                if (explainSeqRef.current !== seq) return;
                setSelection({
                  title: explained.title || title,
                  text: explained.explanation || fallbackText,
                  source: explained.source || payloadSource,
                  loading: false,
                  error: null,
                });
              } catch {
                if (explainSeqRef.current !== seq) return;
                setSelection({
                  title,
                  text: fallbackText,
                  source: payloadSource,
                  loading: false,
                  error: null,
                });
              }
            })();
          }
          break;
        }
        case 'CONFUSION_SIGNAL': {
          setToast("Recorded — we'll revisit this.");
          recordEvent('CONFUSION_SIGNAL', payload);
          break;
        }
        case 'QUIZ_ANSWER': {
          const correct = payload.correct;
          setToast(
            correct === true
              ? 'Answer recorded — correct.'
              : correct === false
                ? "Answer recorded — we'll revisit this."
                : 'Answer recorded.',
          );
          recordEvent('QUIZ_ANSWER', payload);
          break;
        }
        case 'MICRO_EXP_RESULT': {
          setToast('Experiment result recorded.');
          recordEvent('MICRO_EXP_RESULT', payload);
          break;
        }
        case 'ANALOGY_FEEDBACK': {
          const verdict = payload.verdict;
          setToast(
            verdict === 'clicked'
              ? 'Thanks — noted this analogy clicked.'
              : verdict === 'flopped'
                ? "Thanks — noted this analogy didn't land."
                : 'Analogy feedback recorded.',
          );
          recordEvent('ANALOGY_FEEDBACK', payload);
          break;
        }
        case 'POE_ANSWER': {
          recordEvent('POE_ANSWER', payload);
          break;
        }
        case 'TIER_CHANGE': {
          const nextTier = parseDepthTier(
            payload.depthTier ?? payload.depth_tier ?? payload.tier,
          );
          if (nextTier) {
            setActiveTier(nextTier);
            activeTierRef.current = nextTier;
            savedStateRef.current = { ...(savedStateRef.current ?? {}), depthTier: nextTier };
            writeSavedState(stateKey, savedStateRef.current);
          }
          recordEvent('TIER_CHANGE', payload);
          break;
        }
        case 'SCROLL_SYNC': {
          savedStateRef.current = { ...(savedStateRef.current ?? {}), scroll: payload };
          writeSavedState(stateKey, savedStateRef.current);
          break;
        }
        case 'SAVE_INSIGHT': {
          const analogyIdRaw = payload.analogy_id ?? payload.analogyId;
          const schemaTagRaw = payload.schema_tag ?? payload.schemaTag;
          const sectionIdRaw = payload.section_id ?? payload.sectionId;
          const text = payloadText(payload, ['text', 'insight', 'prompt', 'draft', 'note']);
          setInsightDraft({
            text,
            analogyId: typeof analogyIdRaw === 'string' && analogyIdRaw ? analogyIdRaw : null,
            schemaTag: typeof schemaTagRaw === 'string' && schemaTagRaw ? schemaTagRaw : null,
            sectionId: typeof sectionIdRaw === 'string' && sectionIdRaw ? sectionIdRaw : null,
            payload,
          });
          setSaveToMemory(false);
          setInsightError(null);
          setSavedInsight(null);
          setActiveTab('insights');
          setPanelOpen(true);
          setPanelBadge(false);
          break;
        }
        default:
          break;
      }
    };
    window.addEventListener('message', onMessage);
    return () => window.removeEventListener('message', onMessage);
  }, [api, paper.id, explainer.explainerId, stateKey, clearHandshakeTimer, recordEvent, sendInitState]);

  // Theme sync: send SET_THEME only — NEVER call sendInitState(), so depthTier is never reset!
  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;
    let mql: MediaQueryList;
    try {
      mql = window.matchMedia('(prefers-color-scheme: dark)');
    } catch {
      return;
    }
    const onChange = (event?: MediaQueryListEvent) => {
      const theme: 'light' | 'dark' =
        typeof event?.matches === 'boolean' ? (event.matches ? 'dark' : 'light') : currentTheme();
      postToIframe('SET_THEME', { theme });
    };
    if (typeof mql.addEventListener === 'function') {
      mql.addEventListener('change', onChange);
      return () => mql.removeEventListener('change', onChange);
    }
    if (typeof mql.addListener === 'function') {
      mql.addListener(onChange);
      return () => mql.removeListener(onChange);
    }
    return undefined;
  }, [postToIframe]);

  const publicAvailable = viewToken?.publicAvailable ?? explainer.publicAvailable;
  const publicDisabled = publicAvailable === false;
  const effectiveStripPersonal = publicDisabled ? false : stripPersonal;

  useEffect(() => {
    if (publicDisabled && stripPersonal) {
      setStripPersonal(false);
    }
  }, [publicDisabled, stripPersonal]);

  const handleDownload = async () => {
    setDownloading(true);
    setDownloadError(null);
    setDownloadSuccess(null);
    try {
      if (isTauri()) {
        // Blob downloads are ignored by Android/desktop WebViews. Mint a
        // short-lived signed attachment URL and hand it to the system browser.
        const token = await api.getDownloadToken(
          paper.id,
          explainer.explainerId,
          effectiveStripPersonal,
        );
        if (!token.url) {
          throw new Error('Server did not return a download URL.');
        }
        const absoluteUrl = /^https?:\/\//i.test(token.url)
          ? token.url
          : new URL(token.url, window.location.origin).toString();
        await openExternalUrl(absoluteUrl);
        setDownloadSuccess(
          `Opening ${token.filename} (${formatBytes(token.sizeBytes)}) in your browser to download${effectiveStripPersonal ? ' with personal references stripped' : ''}. If no download starts, allow downloads for your browser.`,
        );
        return;
      }
      const result = await api.downloadExplainer(
        paper.id,
        explainer.explainerId,
        effectiveStripPersonal,
      );
      const filename = effectiveStripPersonal
        ? appendPublicSuffix(result.filename)
        : result.filename;
      const started = triggerBlobDownload(result.blob, filename);
      if (!started) {
        setDownloadError('Your browser blocked the download trigger. Try again.');
      } else {
        setDownloadSuccess(
          `Downloaded ${filename} (${formatBytes(result.sizeBytes)})${effectiveStripPersonal ? ' with personal references stripped' : ''}.`,
        );
      }
    } catch (err) {
      setDownloadError(err instanceof Error ? err.message : 'Download failed.');
    } finally {
      setDownloading(false);
    }
  };

  const handleSaveInsight = async () => {
    if (!insightDraft || insightSaving) return;
    const trimmed = insightDraft.text.trim();
    if (!trimmed) {
      setInsightError('Write a short insight before saving.');
      return;
    }
    setInsightSaving(true);
    setInsightError(null);
    try {
      const result = await api.saveInsight(paper.id, {
        explainerId: explainer.explainerId,
        analogyId: insightDraft.analogyId,
        text: trimmed,
        schemaTag: insightDraft.schemaTag,
        sectionId: insightDraft.sectionId,
        saveToMemory,
      });
      setSavedInsight({
        text: trimmed,
        savedToMemory: result.savedToMemory,
        schemaTag: result.schemaTag ?? insightDraft.schemaTag,
      });
      setInsightDraft(null);
      setSaveToMemory(false);
      postToIframe('INSIGHT_STATUS', {
        ok: true,
        text: trimmed,
        status: 'saved',
        message: result.savedToMemory
          ? 'Insight saved and added to memory.'
          : 'Insight saved.',
      });
      setToast(
        result.savedToMemory
          ? 'Insight saved and added to memory.'
          : 'Insight saved to your papers notebook.',
      );
      void loadInsights();
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Could not save the insight.';
      setInsightError(message);
      postToIframe('INSIGHT_STATUS', {
        ok: false,
        text: trimmed,
        status: 'error',
        message,
      });
    } finally {
      setInsightSaving(false);
    }
  };

  const handleDiscardInsight = () => {
    const discardedText = insightDraft?.text ?? '';
    setInsightDraft(null);
    setInsightError(null);
    postToIframe('INSIGHT_STATUS', {
      ok: false,
      text: discardedText,
      status: 'discarded',
      message: 'Insight discarded.',
    });
  };

  const meta = detail.metadata;
  const title = paper.title || meta.title || paper.sourceRef || 'Research paper';
  const sizeBytes = viewToken?.sizeBytes || explainer.sizeBytes;
  const qaOk = explainer.qaOk || Boolean(viewToken?.qaOk);
  const largeArtifact = sizeBytes > ARTIFACT_SIZE_WARN_BYTES;
  const blueprintSource = explainer.blueprintSource ?? null;
  const isFallbackBlueprint = blueprintSource === 'deterministic_fallback';
  const allWarnings = useMemo(() => {
    const combined = [
      ...(explainer.warnings ?? []),
      ...(detail.warnings ?? []),
      ...(isFallbackBlueprint
        ? ['Built with the deterministic fallback blueprint (LLM blueprint unavailable).']
        : []),
    ];
    return Array.from(new Set(combined.filter(Boolean)));
  }, [explainer.warnings, detail.warnings, isFallbackBlueprint]);

  const togglePanel = () => {
    setPanelOpen((open) => {
      if (!open) {
        panelOpenedByToggleRef.current = true;
      }
      return !open;
    });
  };

  return (
    <div
      className="flex min-h-0 flex-1 flex-col bg-[var(--background)]"
      data-testid="explainer-viewer"
    >
      {!focusMode ? (
        <header
          className="sticky top-0 z-30 shrink-0 border-b border-[var(--card-border)] bg-[var(--background)]"
          style={{ paddingTop: 'env(safe-area-inset-top, 0px)' }}
        >
          <div className="flex h-12 flex-nowrap items-center gap-1.5 px-2 sm:gap-2 sm:px-3">
            <Link
              href="/papers"
              aria-label="Back to papers"
              title="Back to papers"
              className={`inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-lg text-sm font-semibold text-[var(--foreground)] transition-colors hover:bg-black/5 dark:hover:bg-white/5 ${FOCUS}`}
            >
              <span aria-hidden="true">←</span>
            </Link>

            <h1
              title={title}
              className="min-w-0 flex-1 truncate text-sm font-semibold text-[var(--foreground)]"
            >
              {title}
            </h1>

            {allWarnings.length > 0 ? (
              <button
                ref={warningButtonRef}
                type="button"
                aria-label={`${allWarnings.length} explainer warning${allWarnings.length === 1 ? '' : 's'}`}
                title={allWarnings.join(' • ')}
                onClick={() => setMenuOpen((open) => !open)}
                className={`inline-flex h-7 shrink-0 items-center gap-1 rounded-full border border-amber-500/40 bg-amber-500/10 px-2 text-[11px] font-semibold text-amber-800 dark:text-amber-200 ${FOCUS}`}
              >
                <span aria-hidden="true">!</span>
                <span className="hidden sm:inline">
                  {isFallbackBlueprint ? 'Fallback' : `${allWarnings.length}`}
                </span>
              </button>
            ) : null}

            <span
              data-testid="viewer-tier-badge"
              title={`Active depth tier: ${formatDepthTier(activeTier)}`}
              className="inline-flex max-w-[7.5rem] shrink-0 items-center truncate rounded-full border border-[var(--card-border)] bg-[var(--card)] px-2.5 py-0.5 text-[11px] font-semibold text-[var(--foreground)] sm:max-w-none"
            >
              {formatDepthTier(activeTier)}
            </span>

            <button
              ref={panelToggleRef}
              type="button"
              className={`relative inline-flex h-9 shrink-0 items-center gap-1.5 rounded-lg border px-2.5 text-xs font-medium transition-colors ${FOCUS} ${
                panelOpen
                  ? 'border-potato-400 bg-potato-50 text-potato-700 dark:bg-potato-900/30 dark:text-potato-300'
                  : 'border-[var(--card-border)] bg-[var(--card)] text-[var(--foreground)] hover:border-potato-300'
              }`}
              aria-expanded={panelOpen}
              aria-controls="explainer-side-panel"
              aria-label={panelOpen ? 'Hide panel' : 'Show panel'}
              onClick={togglePanel}
            >
              <span>Panel</span>
              {panelBadge && !panelOpen ? (
                <span
                  aria-hidden="true"
                  className="h-1.5 w-1.5 rounded-full bg-potato-500"
                />
              ) : null}
            </button>

            <div className="relative shrink-0" ref={moreMenuRef}>
              <button
                ref={moreButtonRef}
                type="button"
                aria-label="More actions"
                aria-haspopup="menu"
                aria-expanded={menuOpen}
                onClick={() => setMenuOpen((open) => !open)}
                className={`inline-flex h-9 w-9 items-center justify-center rounded-lg border border-[var(--card-border)] bg-[var(--card)] text-base font-bold text-[var(--foreground)] transition-colors hover:border-potato-300 ${FOCUS}`}
              >
                <span aria-hidden="true">⋯</span>
              </button>

              {menuOpen ? (
                <div
                  role="menu"
                  aria-label="Explainer actions and details"
                  data-testid="viewer-more-menu"
                  className="fixed right-2 top-[calc(env(safe-area-inset-top,0px)+3.25rem)] z-50 w-[min(20rem,calc(100vw-1rem))] rounded-2xl border border-[var(--card-border)] bg-[var(--card)] p-3 shadow-xl sm:absolute sm:right-0 sm:top-full sm:mt-1.5"
                >
                  <div className="space-y-2 border-b border-[var(--card-border)] pb-3">
                    <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-[var(--muted)]">
                      <span
                        className={`inline-flex items-center rounded-full border px-2 py-0.5 font-semibold ${
                          qaOk
                            ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'
                            : 'border-amber-500/30 bg-amber-500/10 text-amber-800 dark:text-amber-200'
                        }`}
                      >
                        {qaOk ? 'QA passed' : 'QA warning'}
                      </span>
                      {sizeBytes > 0 ? (
                        <span className="rounded-full border border-[var(--card-border)] px-2 py-0.5">
                          {formatBytes(sizeBytes)}
                        </span>
                      ) : null}
                      {explainer.createdAt ? (
                        <span title={explainer.createdAt}>
                          Built {formatDateTime(explainer.createdAt)}
                        </span>
                      ) : null}
                    </div>
                    {blueprintSource ? (
                      <p className="text-[11px] text-[var(--muted)]">
                        Blueprint:{' '}
                        <span
                          className={
                            isFallbackBlueprint
                              ? 'font-semibold text-amber-700 dark:text-amber-300'
                              : 'font-mono text-[var(--foreground)]'
                          }
                        >
                          {blueprintSource}
                        </span>
                      </p>
                    ) : null}
                    {viewToken?.explainerId || explainer.explainerId ? (
                      <p className="truncate font-mono text-[10px] text-[var(--muted)]">
                        {viewToken?.explainerId || explainer.explainerId}
                      </p>
                    ) : null}
                    {largeArtifact ? (
                      <p className="rounded-lg border border-amber-500/30 bg-amber-500/10 px-2 py-1 text-[11px] text-amber-800 dark:text-amber-200">
                        Large file (&gt;12 MB) — may be heavy on mobile.
                      </p>
                    ) : null}
                    {allWarnings.length > 0 ? (
                      <ul className="space-y-1 rounded-lg border border-amber-500/30 bg-amber-500/10 px-2.5 py-1.5 text-[11px] text-amber-800 dark:text-amber-200">
                        {allWarnings.map((warning) => (
                          <li key={warning}>{warning}</li>
                        ))}
                      </ul>
                    ) : null}
                  </div>

                  <div className="space-y-1 py-2">
                    <button
                      type="button"
                      role="menuitem"
                      disabled={tokenLoading}
                      onClick={() => {
                        setMenuOpen(false);
                        void loadToken();
                      }}
                      className={`flex w-full items-center justify-between rounded-lg px-2.5 py-2 text-left text-xs font-medium text-[var(--foreground)] hover:bg-black/5 disabled:opacity-50 dark:hover:bg-white/5 ${FOCUS}`}
                    >
                      <span>{tokenLoading ? 'Refreshing view…' : 'Refresh view'}</span>
                    </button>
                    <button
                      type="button"
                      role="menuitem"
                      onClick={() => {
                        setMenuOpen(false);
                        setFocusMode(true);
                      }}
                      className={`flex w-full items-center justify-between rounded-lg px-2.5 py-2 text-left text-xs font-medium text-[var(--foreground)] hover:bg-black/5 dark:hover:bg-white/5 ${FOCUS}`}
                    >
                      <span>Focus mode</span>
                    </button>
                    {onRecalibrate ? (
                      <button
                        type="button"
                        role="menuitem"
                        onClick={() => {
                          setMenuOpen(false);
                          onRecalibrate();
                        }}
                        className={`flex w-full items-center justify-between rounded-lg px-2.5 py-2 text-left text-xs font-medium text-[var(--foreground)] hover:bg-black/5 dark:hover:bg-white/5 ${FOCUS}`}
                      >
                        <span>Recalibrate</span>
                      </button>
                    ) : null}
                    {onRegenerate ? (
                      <button
                        ref={regenButtonRef}
                        type="button"
                        role="menuitem"
                        disabled={regenerating}
                        onClick={() => {
                          setMenuOpen(false);
                          setConfirmRegenerate(true);
                        }}
                        className={`flex w-full items-center justify-between rounded-lg px-2.5 py-2 text-left text-xs font-medium text-[var(--foreground)] hover:bg-black/5 disabled:opacity-50 dark:hover:bg-white/5 ${FOCUS}`}
                      >
                        <span>{regenerating ? 'Regenerating…' : 'Regenerate'}</span>
                      </button>
                    ) : null}
                  </div>

                  <div className="space-y-2 border-t border-[var(--card-border)] pt-2.5">
                    <label
                      className={`flex items-start gap-2 text-xs ${
                        publicDisabled
                          ? 'cursor-not-allowed text-[var(--muted)] opacity-75'
                          : 'cursor-pointer text-[var(--foreground)]'
                      }`}
                    >
                      <input
                        type="checkbox"
                        checked={effectiveStripPersonal}
                        disabled={publicDisabled}
                        onChange={(event) => setStripPersonal(event.target.checked)}
                        className="mt-0.5 accent-potato-500"
                      />
                      <span>
                        Strip personal references on download
                        {publicDisabled ? (
                          <span className="mt-0.5 block text-[11px] text-[var(--muted)]">
                            Public copy is unavailable for this explainer.
                          </span>
                        ) : null}
                      </span>
                    </label>
                    <button
                      type="button"
                      className={`btn-primary w-full px-3 py-2 text-xs ${FOCUS}`}
                      disabled={downloading}
                      onClick={() => void handleDownload()}
                    >
                      {downloading ? 'Downloading…' : 'Download HTML'}
                    </button>
                    {downloadError ? (
                      <p role="alert" className="text-xs text-red-600 dark:text-red-300">
                        {downloadError}
                      </p>
                    ) : downloadSuccess ? (
                      <p role="status" className="text-xs text-emerald-700 dark:text-emerald-300">
                        {downloadSuccess}
                      </p>
                    ) : null}
                  </div>
                </div>
              ) : null}
            </div>
          </div>
        </header>
      ) : (
        <button
          type="button"
          aria-label="Exit focus mode"
          title="Exit focus mode (Esc)"
          onClick={() => setFocusMode(false)}
          style={{
            top: 'max(env(safe-area-inset-top, 0px), 0.5rem)',
            right: 'max(env(safe-area-inset-right, 0px), 0.5rem)',
          }}
          className={`fixed z-40 inline-flex h-9 items-center gap-1.5 rounded-full border border-[var(--card-border)] bg-[var(--card)]/90 px-3 text-xs font-semibold text-[var(--foreground)] shadow-md backdrop-blur transition-opacity hover:bg-[var(--card)] ${FOCUS}`}
        >
          <span>Exit focus</span>
        </button>
      )}

      {generateError ? (
        <div
          role="alert"
          className="shrink-0 border-b border-red-500/30 bg-red-500/10 px-3 py-2 text-xs text-red-700 dark:text-red-300"
        >
          {generateError}
        </div>
      ) : null}

      <div className="relative flex min-h-0 flex-1 overflow-hidden">
        <section
          className="relative flex min-h-0 min-w-0 flex-1 flex-col bg-[var(--background)]"
          aria-label="Interactive explainer"
        >
          {tokenError || frameError ? (
            <div
              role="alert"
              className="m-3 flex shrink-0 flex-wrap items-center justify-between gap-2 rounded-xl border border-red-500/30 bg-red-500/10 px-3 py-2 text-sm text-red-700 dark:text-red-300"
            >
              <span>
                {frameError ??
                  `${tokenError ?? 'The explainer could not load.'} The secure view token may have expired.`}
              </span>
              <button
                type="button"
                className={`btn-secondary px-3 py-1 text-xs ${FOCUS}`}
                disabled={tokenLoading}
                onClick={() => void loadToken()}
              >
                Refresh view token
              </button>
            </div>
          ) : null}

          {sessionExpired && !tokenError && !frameError ? (
            <div
              role="alert"
              data-testid="session-expired-banner"
              className="m-2 flex shrink-0 flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-800 dark:text-amber-200"
            >
              <span>Session expired — Reload view</span>
              <button
                type="button"
                className={`btn-secondary px-3 py-1 text-xs ${FOCUS}`}
                disabled={tokenLoading}
                onClick={() => void loadToken()}
              >
                Reload view
              </button>
            </div>
          ) : null}

          {tokenLoading && !viewToken ? (
            <div
              className="flex flex-1 flex-col items-center justify-center gap-2 py-16"
              aria-label="Loading explainer"
            >
              <div className="flex gap-1.5">
                <span className="typing-dot" />
                <span className="typing-dot" style={{ animationDelay: '150ms' }} />
                <span className="typing-dot" style={{ animationDelay: '300ms' }} />
              </div>
              <span className="text-xs text-[var(--muted)]">Opening interactive explainer…</span>
            </div>
          ) : null}

          {viewToken?.url ? (
            <iframe
              ref={iframeRef}
              src={viewToken.url}
              sandbox="allow-scripts allow-forms"
              referrerPolicy="no-referrer"
              title={`Interactive explainer for ${title}`}
              data-testid="explainer-iframe"
              onLoad={() => {
                setFrameError(null);
                if (readyReceivedRef.current) {
                  clearHandshakeTimer();
                  setSessionExpired(false);
                } else {
                  startHandshakeTimer();
                }
                sendInitState();
              }}
              onError={() => {
                clearHandshakeTimer();
                setFrameError(
                  'The explainer frame failed to load. Refresh the view token and try again.',
                );
              }}
              className="block min-h-0 w-full flex-1 border-0 bg-[var(--background)]"
            />
          ) : null}

          {!tokenLoading && !viewToken?.url && tokenError ? (
            <div className="flex flex-1 flex-col items-center justify-center gap-2 px-4 py-16 text-center">
              <p className="text-sm text-[var(--muted)]">
                We could not open the explainer view.
              </p>
              <button
                type="button"
                className={`btn-primary px-4 py-2 text-xs ${FOCUS}`}
                onClick={() => void loadToken()}
              >
                Try again
              </button>
            </div>
          ) : null}
        </section>

        {panelOpen ? (
          <>
            <div
              aria-hidden="true"
              onClick={() => {
                setPanelOpen(false);
                panelToggleRef.current?.focus();
              }}
              className="fixed inset-0 z-30 bg-black/40 lg:hidden"
            />
            <aside
              id="explainer-side-panel"
              aria-label="Explainer details"
              data-testid="explainer-side-panel"
              className="fixed inset-x-0 bottom-0 z-40 flex max-h-[70dvh] flex-col rounded-t-2xl border-t border-[var(--card-border)] bg-[var(--card)] pb-safe shadow-2xl lg:static lg:inset-auto lg:z-auto lg:max-h-none lg:w-[22rem] lg:shrink-0 lg:rounded-none lg:border-l lg:border-t-0 lg:pb-0 lg:shadow-none"
            >
              <div
                aria-hidden="true"
                className="mx-auto mt-2 h-1 w-10 shrink-0 rounded-full bg-[var(--card-border)] lg:hidden"
              />
              <div className="flex shrink-0 items-center justify-between gap-2 border-b border-[var(--card-border)] px-3 py-2">
                <div role="tablist" aria-label="Panel sections" className="flex gap-1">
                  <button
                    type="button"
                    role="tab"
                    id="panel-tab-explain"
                    aria-selected={activeTab === 'explain'}
                    aria-controls="panel-tabpanel-explain"
                    onClick={() => setActiveTab('explain')}
                    className={`rounded-lg px-3 py-1.5 text-xs font-semibold transition-colors ${FOCUS} ${
                      activeTab === 'explain'
                        ? 'bg-potato-50 text-potato-700 dark:bg-potato-900/30 dark:text-potato-300'
                        : 'text-[var(--muted)] hover:text-[var(--foreground)]'
                    }`}
                  >
                    Explain
                  </button>
                  <button
                    type="button"
                    role="tab"
                    id="panel-tab-insights"
                    aria-selected={activeTab === 'insights'}
                    aria-controls="panel-tabpanel-insights"
                    onClick={() => setActiveTab('insights')}
                    className={`rounded-lg px-3 py-1.5 text-xs font-semibold transition-colors ${FOCUS} ${
                      activeTab === 'insights'
                        ? 'bg-potato-50 text-potato-700 dark:bg-potato-900/30 dark:text-potato-300'
                        : 'text-[var(--muted)] hover:text-[var(--foreground)]'
                    }`}
                  >
                    Insights
                    {insights.length > 0 ? (
                      <span className="ml-1 text-[10px] opacity-75">({insights.length})</span>
                    ) : null}
                  </button>
                </div>
                <button
                  ref={panelCloseRef}
                  type="button"
                  aria-label="Close panel"
                  onClick={() => {
                    setPanelOpen(false);
                    panelToggleRef.current?.focus();
                  }}
                  className={`inline-flex h-8 w-8 items-center justify-center rounded-lg text-base text-[var(--muted)] hover:bg-black/5 hover:text-[var(--foreground)] dark:hover:bg-white/5 ${FOCUS}`}
                >
                  <span aria-hidden="true">×</span>
                </button>
              </div>

              <div className="scrollbar-thin min-h-0 flex-1 space-y-3 overflow-y-auto p-3 sm:p-4">
                {activeTab === 'explain' ? (
                  <div
                    role="tabpanel"
                    id="panel-tabpanel-explain"
                    aria-labelledby="panel-tab-explain"
                    className="space-y-3"
                  >
                    <section aria-label="Selected explanation">
                      <h2 className="text-xs font-semibold uppercase tracking-wide text-potato-600">
                        Selected explanation
                      </h2>
                      {selection ? (
                        <div
                          className="mt-1.5 rounded-xl border border-[var(--card-border)] bg-[var(--background)] p-3"
                          data-testid="selected-explanation"
                          aria-busy={selection.loading}
                        >
                          <div className="flex flex-wrap items-center justify-between gap-1.5">
                            <p className="text-xs font-semibold text-[var(--foreground)]">
                              {selection.title}
                            </p>
                            {selection.source ? (
                              <span
                                data-testid="selection-source-badge"
                                className="rounded-full border border-[var(--card-border)] bg-[var(--card)] px-2 py-0.5 text-[10px] font-medium uppercase tracking-wide text-[var(--muted)]"
                              >
                                {selection.source}
                              </span>
                            ) : null}
                          </div>
                          {selection.loading ? (
                            <p role="status" className="mt-1.5 text-xs text-[var(--muted)]">
                              Looking up explanation…
                            </p>
                          ) : null}
                          <p className="mt-1 whitespace-pre-wrap text-xs leading-relaxed text-[var(--muted)]">
                            {selection.text}
                          </p>
                          {selection.error ? (
                            <p role="alert" className="mt-1.5 text-[11px] text-red-600 dark:text-red-300">
                              {selection.error}
                            </p>
                          ) : null}
                        </div>
                      ) : (
                        <p className="mt-1.5 text-xs text-[var(--muted)]">
                          Select a term, figure, or passage in the explainer to see its explanation
                          here.
                        </p>
                      )}
                    </section>

                    {telemetryNotice ? (
                      <p role="status" className="text-[11px] text-[var(--muted)]">
                        {telemetryNotice}
                      </p>
                    ) : null}

                    <p className="text-[11px] text-[var(--muted)]">
                      The explainer runs in an isolated sandbox. Only validated{' '}
                      <code className="font-mono">papers.v1</code> messages can update this panel
                      or record activity.
                    </p>
                  </div>
                ) : (
                  <div
                    role="tabpanel"
                    id="panel-tabpanel-insights"
                    aria-labelledby="panel-tab-insights"
                    className="space-y-3"
                  >
                    {insightDraft ? (
                      <section
                        aria-label="Save insight"
                        className="rounded-xl border border-potato-300/60 bg-[var(--background)] p-3"
                        data-testid="insight-draft"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-1.5">
                          <h2 className="text-xs font-semibold text-[var(--foreground)]">
                            Save insight
                          </h2>
                          {insightDraft.schemaTag ? (
                            <span className="rounded-full border border-[var(--card-border)] bg-[var(--card)] px-2 py-0.5 text-[10px] font-medium text-[var(--muted)]">
                              {insightDraft.schemaTag}
                            </span>
                          ) : null}
                        </div>
                        <label className="mt-2 block">
                          <span className="label text-xs">Insight</span>
                          <textarea
                            aria-label="Insight text"
                            rows={4}
                            value={insightDraft.text}
                            disabled={insightSaving}
                            onChange={(event) =>
                              setInsightDraft((draft) =>
                                draft ? { ...draft, text: event.target.value } : draft,
                              )
                            }
                            placeholder="Write the idea you want to keep…"
                            className="input-field min-h-[6rem] resize-y text-sm"
                          />
                        </label>
                        <label className="mt-2 flex cursor-pointer items-start gap-2 text-xs text-[var(--foreground)]">
                          <input
                            type="checkbox"
                            checked={saveToMemory}
                            disabled={insightSaving}
                            onChange={(event) => setSaveToMemory(event.target.checked)}
                            className="mt-0.5 accent-potato-500"
                          />
                          <span>
                            Also save to memory
                            <span className="block text-[11px] text-[var(--muted)]">
                              Default off. When checked, this insight is added to your permanent
                              Potaeto memory store.
                            </span>
                          </span>
                        </label>
                        {insightError ? (
                          <p role="alert" className="mt-2 text-xs text-red-600 dark:text-red-300">
                            {insightError}
                          </p>
                        ) : null}
                        <div className="mt-2 flex flex-wrap gap-2">
                          <button
                            type="button"
                            className={`btn-primary px-3 py-1.5 text-xs ${FOCUS}`}
                            disabled={insightSaving || !insightDraft.text.trim()}
                            onClick={() => void handleSaveInsight()}
                          >
                            {insightSaving
                              ? 'Saving…'
                              : saveToMemory
                                ? 'Save & add to memory'
                                : 'Save insight'}
                          </button>
                          <button
                            type="button"
                            className={`btn-ghost px-3 py-1.5 text-xs ${FOCUS}`}
                            disabled={insightSaving}
                            onClick={handleDiscardInsight}
                          >
                            Discard
                          </button>
                        </div>
                      </section>
                    ) : null}

                    {savedInsight ? (
                      <section
                        aria-label="Saved insight"
                        className="rounded-xl border border-emerald-500/30 bg-emerald-500/10 p-3 text-xs"
                        data-testid="saved-insight"
                      >
                        <p className="font-semibold text-emerald-800 dark:text-emerald-200">
                          {savedInsight.savedToMemory
                            ? 'Saved and added to memory'
                            : 'Saved to your papers notebook'}
                        </p>
                        <p className="mt-1 whitespace-pre-wrap text-[var(--muted)]">
                          {savedInsight.text}
                        </p>
                      </section>
                    ) : null}

                    <section aria-label="Saved insights list" className="space-y-2">
                      <div className="flex items-center justify-between gap-2">
                        <h2 className="text-xs font-semibold uppercase tracking-wide text-potato-600">
                          Saved insights
                        </h2>
                        <button
                          type="button"
                          className={`text-[11px] font-medium text-[var(--muted)] hover:text-potato-600 ${FOCUS}`}
                          disabled={insightsLoading}
                          onClick={() => void loadInsights()}
                        >
                          {insightsLoading ? 'Loading…' : 'Refresh'}
                        </button>
                      </div>
                      {insightsError ? (
                        <p role="alert" className="text-xs text-red-600 dark:text-red-300">
                          {insightsError}
                        </p>
                      ) : insightsLoading && insights.length === 0 ? (
                        <p role="status" className="text-xs text-[var(--muted)]">
                          Loading saved insights…
                        </p>
                      ) : insights.length > 0 ? (
                        <ul className="space-y-2" data-testid="insights-list">
                          {insights.map((item, idx) => (
                            <li
                              key={item.id || `insight-${idx}`}
                              className="rounded-xl border border-[var(--card-border)] bg-[var(--background)] p-2.5 text-xs"
                            >
                              <p className="whitespace-pre-wrap text-[var(--foreground)]">
                                {item.text}
                              </p>
                              <div className="mt-1.5 flex flex-wrap items-center gap-1.5 text-[10px] text-[var(--muted)]">
                                {item.schemaTag ? (
                                  <span className="rounded-full border border-[var(--card-border)] bg-[var(--card)] px-2 py-0.5">
                                    {item.schemaTag}
                                  </span>
                                ) : null}
                                {item.createdAt ? (
                                  <span title={item.createdAt}>
                                    {formatDateTime(item.createdAt)}
                                  </span>
                                ) : null}
                              </div>
                            </li>
                          ))}
                        </ul>
                      ) : (
                        <p className="text-xs text-[var(--muted)]">
                          No saved insights for this paper yet.
                        </p>
                      )}
                    </section>
                  </div>
                )}
              </div>
            </aside>
          </>
        ) : null}
      </div>

      {confirmRegenerate ? (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
          onClick={() => {
            setConfirmRegenerate(false);
            moreButtonRef.current?.focus();
          }}
        >
          <div
            role="alertdialog"
            aria-modal="true"
            aria-labelledby="confirm-regen-title"
            aria-describedby="confirm-regen-desc"
            className="card w-full max-w-sm space-y-3 p-4 shadow-xl sm:p-5"
            onClick={(event) => event.stopPropagation()}
          >
            <h2
              id="confirm-regen-title"
              className="text-base font-semibold text-[var(--foreground)]"
            >
              Regenerate explainer?
            </h2>
            <p id="confirm-regen-desc" className="text-sm text-[var(--muted)]">
              Create a fresh explainer from the latest calibration? The current view is replaced
              when the new one is ready.
            </p>
            <div className="flex flex-wrap justify-end gap-2">
              <button
                ref={cancelRegenRef}
                type="button"
                className={`btn-ghost px-3 py-2 text-xs ${FOCUS}`}
                onClick={() => {
                  setConfirmRegenerate(false);
                  moreButtonRef.current?.focus();
                }}
              >
                Cancel
              </button>
              <button
                type="button"
                className={`btn-primary px-4 py-2 text-xs ${FOCUS}`}
                disabled={regenerating}
                onClick={() => {
                  setConfirmRegenerate(false);
                  if (onRegenerate) void onRegenerate();
                }}
              >
                Confirm regenerate
              </button>
            </div>
          </div>
        </div>
      ) : null}

      {toast ? (
        <div
          role="status"
          aria-live="polite"
          className="fixed bottom-4 left-1/2 z-50 mb-safe flex max-w-[calc(100vw-2rem)] -translate-x-1/2 items-center gap-3 rounded-xl border border-potato-300/60 bg-[var(--card)] px-3.5 py-2 text-sm text-[var(--foreground)] shadow-lg"
        >
          <span>{toast}</span>
          <button
            type="button"
            className="shrink-0 text-xs text-[var(--muted)] hover:text-potato-600"
            aria-label="Dismiss notification"
            onClick={() => setToast(null)}
          >
            ×
          </button>
        </div>
      ) : null}
    </div>
  );
}
