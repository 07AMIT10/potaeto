'use client';

import { Suspense, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import Link from 'next/link';
import { useRouter, useSearchParams } from 'next/navigation';
import {
  CalibrationWizard,
  QuickOverridePanel,
  type CalibrationDoneResult,
} from '@/modules/papers/components/CalibrationWizard';
import { ExplainerViewer } from '@/modules/papers/components/ExplainerViewer';
import { PapersNav } from '@/modules/papers/components/PapersNav';
import {
  CompilingProgress,
  PaperPipelineProgress,
  PaperStatusBadge,
} from '@/modules/papers/components/PaperStatus';
import { PapersApi } from '@/modules/papers/lib/api';
import {
  DEPTH_TIER_OPTIONS,
  isActivePaperStatus,
  type CalibrationStart,
  type CalibrationVector,
  type DepthTier,
  type PaperDetail,
  type PaperSummary,
} from '@/modules/papers/lib/types';

const FOCUS =
  'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-potato-400 focus-visible:ring-offset-2 focus-visible:ring-offset-[var(--background)]';

const AWAITING_NEW_EXPLAINER = '__awaiting_new__';
const POLL_BASE_MS = 1800;
const POLL_MAX_MS = 15000;

const QUICK_TIERS = DEPTH_TIER_OPTIONS.map((option) => ({
  id: option.value,
  label: option.label,
  description: option.description,
}));

function isCompileFailureStage(stage: string | null | undefined): boolean {
  if (!stage) return false;
  const lowered = stage.toLowerCase();
  return (
    lowered === 'compiling' ||
    lowered === 'compile' ||
    lowered === 'explainer' ||
    lowered === 'qa' ||
    lowered === 'rendering'
  );
}

function isIngestFailureStage(stage: string | null | undefined): boolean {
  if (!stage) return false;
  const lowered = stage.toLowerCase();
  if (isCompileFailureStage(lowered)) return false;
  // Any non-compile/non-terminal failed stage (acquiring, parsing, analyzing,
  // graph, legacy ingest/queued, …) belongs to ingestion and should be retried
  // via retryIngest rather than recompiling an explainer.
  return !['ready', 'needs_calibration', 'done', 'complete', 'completed'].includes(lowered);
}

function ViewFallback() {
  return (
    <main className="papers-touch mx-auto flex min-h-dvh w-full max-w-4xl flex-col items-center justify-center px-6 pt-safe pb-safe">
      <div className="flex gap-1.5">
        <span className="typing-dot" />
        <span className="typing-dot" style={{ animationDelay: '150ms' }} />
        <span className="typing-dot" style={{ animationDelay: '300ms' }} />
      </div>
      <span className="sr-only">Loading paper…</span>
    </main>
  );
}

function paperDisplayTitle(detail: PaperDetail | null): string {
  if (!detail) return 'Paper';
  const paper = detail.paper;
  return (
    paper.title.trim() ||
    detail.metadata.title.trim() ||
    paper.sourceRef.trim() ||
    'Untitled paper'
  );
}

function errorMessage(err: unknown, fallback: string): string {
  return err instanceof Error && err.message ? err.message : fallback;
}

function PaperHeaderCard({
  detail,
  onBackToExplainer,
}: {
  detail: PaperDetail;
  onBackToExplainer?: () => void;
}) {
  const paper: PaperSummary = detail.paper;
  const title = paperDisplayTitle(detail);
  const authors = paper.authors.length > 0 ? paper.authors : detail.metadata.authors;
  return (
    <header className="card mb-4 p-4 sm:p-5">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h1 className="text-lg font-bold tracking-tight text-[var(--foreground)] sm:text-xl">
              {title}
            </h1>
            <PaperStatusBadge status={paper.status} />
          </div>
          {authors.length > 0 ? (
            <p className="mt-0.5 text-xs text-[var(--muted)]" title={authors.join(', ')}>
              {authors.join(', ')}
            </p>
          ) : null}
          <div className="mt-2 flex flex-wrap items-center gap-1.5 text-[11px] text-[var(--muted)]">
            {paper.sourceKind || paper.sourceRef ? (
              <span className="rounded-full border border-[var(--card-border)] bg-[var(--background)] px-2 py-0.5 font-mono">
                {[paper.sourceKind, paper.sourceRef].filter(Boolean).join(' · ')}
              </span>
            ) : null}
            {detail.metadata.venue ? <span>{detail.metadata.venue}</span> : null}
            {detail.metadata.year ? <span>{detail.metadata.year}</span> : null}
          </div>
        </div>
        {onBackToExplainer ? (
          <button
            type="button"
            className={`btn-secondary px-3 py-1.5 text-xs ${FOCUS}`}
            onClick={onBackToExplainer}
          >
            ← Back to explainer
          </button>
        ) : null}
      </div>
      {detail.metadata.abstract ? (
        <p className="mt-3 line-clamp-4 text-xs leading-relaxed text-[var(--muted)]">
          {detail.metadata.abstract}
        </p>
      ) : null}
    </header>
  );
}

function PapersViewContent() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const paperId = searchParams?.get('id')?.trim() ?? '';
  const requestedExplainerId = searchParams?.get('explainer')?.trim() ?? '';
  const [api] = useState(() => new PapersApi());

  const [detail, setDetail] = useState<PaperDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [pollStale, setPollStale] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionBusy, setActionBusy] = useState(false);
  const [compileFailed, setCompileFailed] = useState(false);

  const [includeJournal, setIncludeJournal] = useState(false);
  const [calibrationStart, setCalibrationStart] = useState<CalibrationStart | null>(null);
  const [recalibrating, setRecalibrating] = useState(false);
  const [pendingExplainerId, setPendingExplainerId] = useState<string | null>(null);
  const [awaitingCompileStart, setAwaitingCompileStart] = useState(false);
  const [calibrationVector, setCalibrationVector] = useState<CalibrationVector | null>(null);
  const [calibrationSummary, setCalibrationSummary] = useState<string | null>(null);
  const [wizardKey, setWizardKey] = useState(0);

  const [quickOpen, setQuickOpen] = useState(false);
  const [quickBusy, setQuickBusy] = useState(false);
  const [quickError, setQuickError] = useState<string | null>(null);

  const pollInFlightRef = useRef(false);
  const pollFailuresRef = useRef(0);
  const compileRequestRef = useRef(false);
  const detailRef = useRef<PaperDetail | null>(null);
  const preCompileExplainerIdRef = useRef<string | null>(null);
  const sawCompilingRef = useRef(false);

  const fetchDetail = useCallback(
    async (silent = false): Promise<PaperDetail | null> => {
      if (!paperId) return null;
      if (!silent) setLoadError(null);
      try {
        const next = await api.getDetail(paperId);
        detailRef.current = next;
        setDetail(next);
        pollFailuresRef.current = 0;
        setPollStale(false);
        return next;
      } catch (err) {
        if (!silent) {
          setLoadError(err instanceof Error ? err.message : 'Could not load this paper.');
        } else {
          pollFailuresRef.current += 1;
          if (pollFailuresRef.current >= 2) {
            setPollStale(true);
          }
        }
        return null;
      } finally {
        if (!silent) setLoading(false);
      }
    },
    [api, paperId],
  );

  // Reset local view state and load the paper whenever the query id changes.
  useEffect(() => {
    detailRef.current = null;
    preCompileExplainerIdRef.current = null;
    sawCompilingRef.current = false;
    pollFailuresRef.current = 0;
    setPollStale(false);
    setDetail(null);
    setCalibrationStart(null);
    setRecalibrating(false);
    setPendingExplainerId(null);
    setAwaitingCompileStart(false);
    setCalibrationVector(null);
    setCalibrationSummary(null);
    setActionError(null);
    setCompileFailed(false);
    setQuickOpen(false);
    setQuickError(null);
    setIncludeJournal(false);
    setLoading(true);
    setLoadError(null);
    if (!paperId) {
      setLoading(false);
      return;
    }
    void fetchDetail(false);
  }, [paperId, fetchDetail]);

  const status = detail?.paper.status;
  const activeIngest = status ? isActivePaperStatus(status) && status !== 'compiling' : false;

  const isPendingExplainerReady = useCallback(
    (current: PaperDetail | null, pending: string | null): boolean => {
      if (!current || !pending || current.paper.status !== 'ready') return false;
      const latestId = current.latestExplainer?.explainerId ?? current.paper.explainerId ?? null;
      if (pending !== AWAITING_NEW_EXPLAINER) {
        return (
          current.latestExplainer?.explainerId === pending ||
          current.paper.explainerId === pending
        );
      }
      if (!latestId) return false;
      const prevId = preCompileExplainerIdRef.current;
      if (latestId !== prevId) return true;
      return sawCompilingRef.current;
    },
    [],
  );

  const awaitingCompile =
    pendingExplainerId !== null &&
    status !== 'failed' &&
    !isPendingExplainerReady(detail, pendingExplainerId);

  const shouldPoll = Boolean(
    paperId && detail && (activeIngest || status === 'compiling' || awaitingCompile),
  );

  useEffect(() => {
    if (!shouldPoll) return;
    let cancelled = false;
    let timer: number | undefined;

    const schedule = () => {
      if (cancelled) return;
      if (typeof document !== 'undefined' && document.hidden) return;
      const delay = Math.min(
        POLL_MAX_MS,
        POLL_BASE_MS * Math.pow(2, Math.min(pollFailuresRef.current, 4)),
      );
      timer = window.setTimeout(() => {
        if (cancelled || (typeof document !== 'undefined' && document.hidden)) return;
        if (pollInFlightRef.current) {
          schedule();
          return;
        }
        pollInFlightRef.current = true;
        void fetchDetail(true).finally(() => {
          pollInFlightRef.current = false;
          schedule();
        });
      }, delay);
    };

    const onVisibility = () => {
      if (typeof document === 'undefined') return;
      if (document.hidden) {
        if (timer !== undefined) window.clearTimeout(timer);
        timer = undefined;
      } else if (!pollInFlightRef.current) {
        pollInFlightRef.current = true;
        void fetchDetail(true).finally(() => {
          pollInFlightRef.current = false;
          schedule();
        });
      }
    };

    schedule();
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      cancelled = true;
      if (timer !== undefined) window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [shouldPoll, fetchDetail]);

  // Track compiling transitions and clear pending compile marker when the new explainer is ready.
  useEffect(() => {
    if (!detail || !pendingExplainerId) return;
    if (detail.paper.status === 'compiling') {
      sawCompilingRef.current = true;
      return;
    }
    if (detail.paper.status === 'failed') {
      setPendingExplainerId(null);
      preCompileExplainerIdRef.current = null;
      sawCompilingRef.current = false;
      return;
    }
    if (isPendingExplainerReady(detail, pendingExplainerId)) {
      const nextExplainerId =
        detail.latestExplainer?.explainerId ?? detail.paper.explainerId ?? '';
      setPendingExplainerId(null);
      preCompileExplainerIdRef.current = null;
      sawCompilingRef.current = false;
      if (requestedExplainerId && requestedExplainerId !== nextExplainerId) {
        router.replace(`/papers/view?id=${encodeURIComponent(paperId)}`);
      }
    }
  }, [detail, pendingExplainerId, isPendingExplainerReady, requestedExplainerId, paperId, router]);

  const explainerForView = useMemo(() => {
    if (!detail) return null;
    if (requestedExplainerId) {
      const requested = detail.explainers.find(
        (explainer) => explainer.explainerId === requestedExplainerId,
      );
      if (requested) return requested;
    }
    return detail.latestExplainer ?? detail.explainers[0] ?? null;
  }, [detail, requestedExplainerId]);

  const triggerCompile = useCallback(
    async (opts?: { includeJournalFlag?: boolean }) => {
      if (!paperId || compileRequestRef.current) return;
      compileRequestRef.current = true;
      setActionBusy(true);
      setActionError(null);
      setCompileFailed(false);
      preCompileExplainerIdRef.current =
        detailRef.current?.latestExplainer?.explainerId ??
        detailRef.current?.paper.explainerId ??
        null;
      sawCompilingRef.current = false;
      try {
        const result = await api.createExplainer(
          paperId,
          undefined,
          opts?.includeJournalFlag ?? false,
        );
        if (result.status === 'failed') {
          setPendingExplainerId(null);
          preCompileExplainerIdRef.current = null;
          setCompileFailed(true);
          setActionError('Compiling the explainer failed. Try again.');
          return;
        }
        if (result.status === 'compiling') {
          sawCompilingRef.current = true;
        }
        setPendingExplainerId(result.explainerId || AWAITING_NEW_EXPLAINER);
        await fetchDetail(true);
      } catch (err) {
        setPendingExplainerId(null);
        preCompileExplainerIdRef.current = null;
        setCompileFailed(true);
        setActionError(errorMessage(err, 'Could not build the explainer.'));
      } finally {
        compileRequestRef.current = false;
        setAwaitingCompileStart(false);
        setActionBusy(false);
      }
    },
    [api, paperId, fetchDetail],
  );

  const handleStartCalibration = async () => {
    if (!paperId || actionBusy) return;
    setActionBusy(true);
    setActionError(null);
    try {
      const start = await api.startCalibration(paperId, includeJournal);
      setCalibrationStart(start);
      setWizardKey((key) => key + 1);
      setQuickOpen(false);
      setCompileFailed(false);
    } catch (err) {
      setActionError(errorMessage(err, 'Could not start calibration.'));
    } finally {
      setActionBusy(false);
    }
  };

  const handleWizardDone = useCallback(
    async (result: CalibrationDoneResult) => {
      setCalibrationStart(null);
      setAwaitingCompileStart(true);
      setCalibrationVector(result.vector);
      setCalibrationSummary(result.summary);
      setRecalibrating(false);
      await triggerCompile({ includeJournalFlag: includeJournal });
    },
    [includeJournal, triggerCompile],
  );

  const handleIntroQuickOverride = async (tier: DepthTier) => {
    if (!paperId || quickBusy) return;
    setQuickBusy(true);
    setQuickError(null);
    setAwaitingCompileStart(true);
    try {
      const result = await api.quickOverride(paperId, tier);
      setQuickOpen(false);
      setCalibrationVector(result.vector);
      setCalibrationSummary(result.summary);
      setCalibrationStart(null);
      setRecalibrating(false);
      await triggerCompile({ includeJournalFlag: includeJournal });
    } catch (err) {
      setAwaitingCompileStart(false);
      setQuickError(errorMessage(err, 'Quick override failed.'));
    } finally {
      setQuickBusy(false);
    }
  };

  const handleRecalibrate = () => {
    setRecalibrating(true);
    setCalibrationStart(null);
    setIncludeJournal(Boolean(detailRef.current?.calibration.includeJournal));
    setActionError(null);
    setCompileFailed(false);
    setQuickOpen(false);
    setQuickError(null);
  };

  const handleCancelRecalibrate = () => {
    setRecalibrating(false);
    setCalibrationStart(null);
    setActionError(null);
    setCompileFailed(false);
    setQuickOpen(false);
    setQuickError(null);
  };

  const handleRegenerate = async () => {
    await triggerCompile({ includeJournalFlag: includeJournal });
  };

  const handleFailedRetry = async () => {
    if (!paperId || actionBusy) return;
    const failedStage = detail?.lastFailedStage ?? detail?.paper.lastFailedStage ?? null;
    const hasVector = Boolean(detail?.calibration.vector ?? calibrationVector);
    const shouldRetryCompile =
      compileFailed ||
      isCompileFailureStage(failedStage) ||
      (hasVector && !isIngestFailureStage(failedStage));

    if (shouldRetryCompile) {
      const journalFlag =
        includeJournal || Boolean(detail?.calibration.includeJournal);
      await triggerCompile({ includeJournalFlag: journalFlag });
      return;
    }
    setActionBusy(true);
    setActionError(null);
    try {
      await api.retryIngest(paperId);
      await fetchDetail(true);
    } catch (err) {
      setActionError(errorMessage(err, 'Could not retry this paper.'));
    } finally {
      setActionBusy(false);
    }
  };

  if (!paperId) {
    return (
      <div className="papers-touch min-h-dvh">
        <main className="mx-auto w-full max-w-3xl px-3 pt-safe pb-safe sm:px-6">
          <PapersNav />
          <div
            role="alert"
            className="card px-4 py-8 text-center"
            data-testid="no-paper-selected"
          >
            <p className="font-medium text-[var(--foreground)]">No paper selected</p>
            <p className="mt-1 text-sm text-[var(--muted)]">
              This link does not name a research paper. Open Papers and choose a paper to view it
              here.
            </p>
            <Link href="/papers" className={`btn-primary mt-4 px-5 py-2.5 text-sm ${FOCUS}`}>
              Back to papers
            </Link>
          </div>
        </main>
      </div>
    );
  }

  if (loading && !detail) {
    return (
      <div className="papers-touch min-h-dvh">
        <main className="mx-auto w-full max-w-4xl px-3 pt-safe pb-safe sm:px-6">
          <PapersNav current="Paper" showBack />
          <div
            className="flex flex-col items-center justify-center gap-2 py-20"
            aria-label="Loading paper"
          >
            <div className="flex gap-1.5">
              <span className="typing-dot" />
              <span className="typing-dot" style={{ animationDelay: '150ms' }} />
              <span className="typing-dot" style={{ animationDelay: '300ms' }} />
            </div>
            <span className="text-xs text-[var(--muted)]">Loading paper…</span>
          </div>
        </main>
      </div>
    );
  }

  if (!detail) {
    return (
      <div className="papers-touch min-h-dvh">
        <main className="mx-auto w-full max-w-3xl px-3 pt-safe pb-safe sm:px-6">
          <PapersNav current="Paper" showBack />
          <div role="alert" className="card px-4 py-8 text-center">
            <p className="font-medium text-[var(--foreground)]">Could not load this paper</p>
            <p className="mt-1 text-sm text-[var(--muted)]">
              {loadError ?? 'The paper could not be found.'}
            </p>
            <div className="mt-4 flex flex-wrap justify-center gap-2">
              <button
                type="button"
                className={`btn-primary px-5 py-2.5 text-sm ${FOCUS}`}
                onClick={() => {
                  setLoading(true);
                  void fetchDetail(false);
                }}
              >
                Try again
              </button>
              <Link href="/papers" className="btn-secondary px-5 py-2.5 text-sm">
                Back to papers
              </Link>
            </div>
          </div>
        </main>
      </div>
    );
  }

  const paper = detail.paper;
  const displayTitle = paperDisplayTitle(detail);
  const vector = detail.calibration.vector ?? calibrationVector;
  const hasExistingExplainer = Boolean(explainerForView);
  const compileFailedWithoutExplainer = compileFailed && !hasExistingExplainer;
  const isCompiling =
    !compileFailedWithoutExplainer &&
    (pendingExplainerId !== null || status === 'compiling' || awaitingCompileStart);
  const showCalibrationFlow =
    !pendingExplainerId &&
    !awaitingCompileStart &&
    !compileFailedWithoutExplainer &&
    status !== 'compiling' &&
    status !== 'failed' &&
    !(
      status === 'ready' &&
      !recalibrating &&
      !calibrationStart &&
      hasExistingExplainer
    ) &&
    (status === 'needs_calibration' ||
      recalibrating ||
      calibrationStart !== null ||
      (status === 'ready' && !explainerForView && !detail.calibration.available));
  const showViewer =
    status === 'ready' &&
    hasExistingExplainer &&
    !recalibrating &&
    !calibrationStart &&
    pendingExplainerId === null;

  if (showViewer && explainerForView) {
    return (
      <div className="papers-touch flex h-dvh w-full flex-col overflow-hidden bg-[var(--background)]">
        <main className="mx-auto flex min-h-0 w-full max-w-[1440px] flex-1 flex-col overflow-hidden">
          <ExplainerViewer
            api={api}
            paper={paper}
            detail={detail}
            explainer={explainerForView}
            calibration={vector}
            onRecalibrate={handleRecalibrate}
            onRegenerate={() => void handleRegenerate()}
            regenerating={actionBusy}
            generateError={compileFailed ? actionError : null}
          />
        </main>
      </div>
    );
  }

  const masteredConcepts = detail.prerequisites.filter((concept) => concept.mastered);
  const pendingConcepts = detail.prerequisites.filter((concept) => !concept.mastered);
  const structuralDescription =
    detail.structural.description || detail.structural.mechanismSummary || '';

  return (
    <div className="papers-touch min-h-dvh">
      <main className="mx-auto w-full max-w-5xl px-3 pt-safe pb-safe sm:px-6">
        <PapersNav current={displayTitle} showBack />

        {pollStale ? (
          <div
            role="status"
            data-testid="paper-poll-stale"
            className="mb-3 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs text-amber-800 dark:text-amber-200"
          >
            <span>Status updates are delayed — retrying automatically.</span>
            <button
              type="button"
              className="underline underline-offset-2"
              onClick={() => void fetchDetail(true)}
            >
              Refresh now
            </button>
          </div>
        ) : null}

        {status === 'failed' ? (
          <>
            <PaperHeaderCard
              detail={detail}
              onBackToExplainer={
                hasExistingExplainer && (recalibrating || calibrationStart !== null)
                  ? handleCancelRecalibrate
                  : undefined
              }
            />
            <section className="card mb-4 p-5" aria-label="Processing failure">
              <div className="flex flex-wrap items-start justify-between gap-2">
                <h2 className="text-base font-semibold text-[var(--foreground)]">
                  Processing failed
                </h2>
                <PaperStatusBadge status="failed" />
              </div>
              <p role="alert" className="mt-2 text-sm text-red-700 dark:text-red-300">
                {paper.error || paper.message || 'The paper pipeline failed.'}
              </p>
              {detail.lastFailedStage ? (
                <p className="mt-1 text-xs text-[var(--muted)]">
                  Last stage: <span className="font-mono">{detail.lastFailedStage}</span>
                </p>
              ) : null}
              {actionError ? (
                <p role="alert" className="mt-2 text-sm text-red-600 dark:text-red-300">
                  {actionError}
                </p>
              ) : null}
              <div className="mt-4 flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  className={`btn-primary px-4 py-2 text-sm ${FOCUS}`}
                  disabled={actionBusy}
                  onClick={() => void handleFailedRetry()}
                >
                  {actionBusy ? 'Retrying…' : 'Retry'}
                </button>
                <Link href="/papers" className="btn-secondary px-4 py-2 text-sm">
                  ← Back to papers
                </Link>
              </div>
            </section>
          </>
        ) : isCompiling ? (
          <>
            <PaperHeaderCard detail={detail} />
            {actionError ? (
              <div
                role="alert"
                className="mb-4 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-red-500/30 bg-red-500/10 px-3 py-2 text-sm text-red-700 dark:text-red-300"
              >
                <span>{actionError}</span>
                <button
                  type="button"
                  className={`btn-secondary px-3 py-1 text-xs ${FOCUS}`}
                  disabled={actionBusy}
                  onClick={() => void triggerCompile({ includeJournalFlag: includeJournal })}
                >
                  {actionBusy ? 'Retrying…' : 'Retry'}
                </button>
              </div>
            ) : null}
            <CompilingProgress
              paper={paper}
              vector={calibrationVector ?? detail.calibration.vector}
              summary={calibrationSummary}
              onCancel={
                hasExistingExplainer && recalibrating ? handleCancelRecalibrate : undefined
              }
            />
          </>
        ) : activeIngest ? (
          <>
            <PaperHeaderCard detail={detail} />
            <PaperPipelineProgress paper={paper} />
          </>
        ) : showCalibrationFlow ? (
          <>
            <PaperHeaderCard
              detail={detail}
              onBackToExplainer={
                hasExistingExplainer && (recalibrating || calibrationStart !== null)
                  ? handleCancelRecalibrate
                  : undefined
              }
            />
            {calibrationStart ? (
              <CalibrationWizard
                key={wizardKey}
                api={api}
                paperId={paperId}
                start={calibrationStart}
                onDone={handleWizardDone}
                onCancel={hasExistingExplainer ? handleCancelRecalibrate : undefined}
              />
            ) : (
              <div className="space-y-3">
                <section className="card p-4 sm:p-5" aria-label="Calibration intro">
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    <div>
                      <h2 className="text-base font-semibold text-[var(--foreground)]">
                        Calibrate before we build your explainer
                      </h2>
                      <p className="mt-1 text-sm text-[var(--muted)]">
                        A few short questions set the depth, analogies, and which prerequisites
                        we can skip.
                      </p>
                    </div>
                    <button
                      type="button"
                      className={`btn-secondary shrink-0 px-3 py-1.5 text-xs ${FOCUS}`}
                      aria-expanded={quickOpen}
                      onClick={() => {
                        setQuickOpen((open) => !open);
                        setQuickError(null);
                      }}
                    >
                      <span aria-hidden="true">⚡</span> Quick override: pick depth tier directly
                    </button>
                  </div>

                  {quickOpen ? (
                    <div className="mt-3">
                      <QuickOverridePanel
                        tiers={QUICK_TIERS}
                        busy={quickBusy}
                        error={quickError}
                        onConfirm={handleIntroQuickOverride}
                        onCancel={() => {
                          setQuickOpen(false);
                          setQuickError(null);
                        }}
                      />
                    </div>
                  ) : null}

                  {structuralDescription ? (
                    <div className="mt-4 rounded-xl border border-[var(--card-border)] bg-[var(--background)] p-3">
                      <p className="text-xs font-semibold uppercase tracking-wide text-potato-600">
                        What this paper is doing
                      </p>
                      <p className="mt-1 text-sm text-[var(--foreground)]">
                        {structuralDescription}
                      </p>
                      {detail.structural.mechanismSummary &&
                      detail.structural.mechanismSummary !== structuralDescription ? (
                        <p className="mt-2 text-xs text-[var(--muted)]">
                          {detail.structural.mechanismSummary}
                        </p>
                      ) : null}
                    </div>
                  ) : null}

                  {detail.prerequisites.length > 0 ? (
                    <div className="mt-3" data-testid="prerequisites-summary">
                      <p className="text-xs font-semibold text-[var(--foreground)]">
                        Prerequisite concepts
                      </p>
                      <div className="mt-1.5 flex flex-wrap gap-1.5">
                        {masteredConcepts.map((concept) => (
                          <span
                            key={concept.conceptId}
                            className="inline-flex items-center gap-1 rounded-full border border-emerald-500/30 bg-emerald-500/10 px-2.5 py-0.5 text-[11px] text-emerald-800 dark:text-emerald-200"
                            title={concept.description || concept.stage || 'Already mastered'}
                          >
                            <span aria-hidden="true">✓</span> {concept.title}
                            <span className="opacity-70">mastered</span>
                          </span>
                        ))}
                        {pendingConcepts.slice(0, 12).map((concept) => (
                          <span
                            key={concept.conceptId}
                            className="inline-flex items-center rounded-full border border-[var(--card-border)] bg-[var(--background)] px-2.5 py-0.5 text-[11px] text-[var(--foreground)]"
                            title={concept.description || concept.title}
                          >
                            {concept.title}
                          </span>
                        ))}
                        {pendingConcepts.length > 12 ? (
                          <span className="text-[11px] text-[var(--muted)]">
                            +{pendingConcepts.length - 12} more
                          </span>
                        ) : null}
                      </div>
                      {masteredConcepts.length > 0 ? (
                        <p className="mt-1.5 text-[11px] text-[var(--muted)]">
                          {masteredConcepts.length} mastered concept
                          {masteredConcepts.length === 1 ? '' : 's'} will be auto-skipped.
                        </p>
                      ) : null}
                    </div>
                  ) : null}

                  <div className="mt-4 rounded-xl border border-[var(--card-border)] bg-[var(--background)] p-3">
                    <label className="flex cursor-pointer items-start gap-2 text-sm text-[var(--foreground)]">
                      <input
                        type="checkbox"
                        checked={includeJournal}
                        onChange={(event) => setIncludeJournal(event.target.checked)}
                        aria-label="Include Self Journal for private analogies"
                        className="mt-0.5 accent-potato-500"
                      />
                      <span>
                        Include my Self Journal for analogies (optional)
                        <span className="mt-0.5 block text-xs text-[var(--muted)]">
                          Default off. Journal entries are used only privately to suggest
                          analogies, are strictly private context, and are excluded from public
                          layers and downloads.
                        </span>
                      </span>
                    </label>
                  </div>

                  {actionError ? (
                    <div
                      role="alert"
                      className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-red-500/30 bg-red-500/10 px-3 py-2 text-sm text-red-700 dark:text-red-300"
                    >
                      <span>{actionError}</span>
                      <button
                        type="button"
                        className={`btn-secondary px-3 py-1 text-xs ${FOCUS}`}
                        disabled={actionBusy}
                        onClick={() => void handleStartCalibration()}
                      >
                        Retry
                      </button>
                    </div>
                  ) : null}

                  <div className="mt-4 flex flex-wrap items-center gap-2">
                    <button
                      type="button"
                      className={`btn-primary px-5 py-2.5 text-sm ${FOCUS}`}
                      disabled={actionBusy}
                      onClick={() => void handleStartCalibration()}
                    >
                      {actionBusy ? 'Starting…' : 'Start calibration'}
                    </button>
                    {hasExistingExplainer ? (
                      <button
                        type="button"
                        className={`btn-secondary px-4 py-2 text-sm ${FOCUS}`}
                        disabled={actionBusy}
                        onClick={handleCancelRecalibrate}
                      >
                        Cancel recalibration
                      </button>
                    ) : null}
                  </div>
                </section>
              </div>
            )}
          </>
        ) : (
          <>
            <PaperHeaderCard detail={detail} />
            <section className="card p-5 text-center" aria-label="Generate explainer">
              <h2 className="text-base font-semibold text-[var(--foreground)]">
                No explainer built yet
              </h2>
              <p className="mx-auto mt-1 max-w-md text-sm text-[var(--muted)]">
                This paper has a calibration ready. Generate the interactive explainer to open it
                here.
              </p>
              {actionError ? (
                <p role="alert" className="mt-3 text-sm text-red-600 dark:text-red-300">
                  {actionError}
                </p>
              ) : null}
              <div className="mt-4 flex flex-wrap justify-center gap-2">
                <button
                  type="button"
                  className={`btn-primary px-4 py-2 text-sm ${FOCUS}`}
                  disabled={actionBusy}
                  onClick={() => void triggerCompile({ includeJournalFlag: includeJournal })}
                >
                  {actionBusy ? 'Building…' : compileFailed ? 'Retry' : 'Generate explainer'}
                </button>
                <button
                  type="button"
                  className={`btn-secondary px-4 py-2 text-sm ${FOCUS}`}
                  disabled={actionBusy}
                  onClick={handleRecalibrate}
                >
                  Recalibrate
                </button>
              </div>
            </section>
          </>
        )}

        {loadError && detail ? (
          <p role="status" className="mt-3 text-xs text-[var(--muted)]">
            {loadError}
          </p>
        ) : null}
      </main>
    </div>
  );
}

export default function PapersViewPage() {
  return (
    <Suspense fallback={<ViewFallback />}>
      <PapersViewContent />
    </Suspense>
  );
}
