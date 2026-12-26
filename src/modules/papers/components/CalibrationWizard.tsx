'use client';

import { useEffect, useRef, useState } from 'react';
import type { PapersApi } from '@/modules/papers/lib/api';
import {
  CERTAINTY_OPTIONS,
  PAPER_GOAL_OPTIONS,
  type CalibrationAnswer,
  type CalibrationStart,
  type CalibrationStep,
  type CalibrationVector,
  type Certainty,
  type DepthTier,
  type PaperGoal,
  type QuickOverrideTier,
} from '@/modules/papers/lib/types';
import { PaperProgressBar } from './PaperStatus';

const FOCUS =
  'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-potato-400 focus-visible:ring-offset-2 focus-visible:ring-offset-[var(--background)]';

export interface QuickOverridePanelProps {
  tiers: QuickOverrideTier[];
  busy?: boolean;
  error?: string | null;
  onConfirm: (tier: DepthTier) => void | Promise<void>;
  onCancel?: () => void;
}

/**
 * Shared depth-tier bypass panel used both on the calibration intro card and
 * inside the wizard. Selecting a tier and confirming calls quick override.
 */
export function QuickOverridePanel({
  tiers,
  busy = false,
  error = null,
  onConfirm,
  onCancel,
}: QuickOverridePanelProps) {
  const [selectedTier, setSelectedTier] = useState<DepthTier | null>(null);
  return (
    <section
      className="rounded-xl border border-potato-300/60 bg-[var(--background)] p-3 sm:p-4"
      aria-label="Quick override depth tier"
      data-testid="quick-override-panel"
    >
      <div className="mb-2">
        <h3 className="text-sm font-semibold text-[var(--foreground)]">
          Quick override: pick depth tier directly
        </h3>
        <p className="text-xs text-[var(--muted)]">
          Skip the diagnostic probes and compile the explainer at a fixed level.
        </p>
      </div>
      <div role="radiogroup" aria-label="Depth tier" className="grid gap-2 sm:grid-cols-2">
        {tiers.map((tier) => {
          const selected = selectedTier === tier.id;
          return (
            <label
              key={tier.id}
              className={`flex cursor-pointer items-start gap-2 rounded-xl border px-3 py-2.5 text-sm transition-colors ${FOCUS} ${
                selected
                  ? 'border-potato-400 bg-potato-50 dark:bg-potato-900/30'
                  : 'border-[var(--card-border)] bg-[var(--card)] hover:border-potato-300'
              }`}
            >
              <input
                type="radio"
                name="quick-override-tier"
                value={tier.id}
                checked={selected}
                onChange={() => setSelectedTier(tier.id)}
                disabled={busy}
                className="mt-0.5 accent-potato-500"
              />
              <span className="min-w-0">
                <span className="block font-semibold text-[var(--foreground)]">{tier.label}</span>
                <span className="block text-xs text-[var(--muted)]">{tier.description}</span>
              </span>
            </label>
          );
        })}
      </div>
      {error ? (
        <p role="alert" className="mt-2 text-xs text-red-600 dark:text-red-300">
          {error}
        </p>
      ) : null}
      <div className="mt-3 flex flex-wrap items-center gap-2">
        <button
          type="button"
          className={`btn-primary px-4 py-1.5 text-xs ${FOCUS}`}
          disabled={!selectedTier || busy}
          onClick={() => {
            if (selectedTier) void onConfirm(selectedTier);
          }}
        >
          {busy ? 'Applying…' : 'Use this depth tier'}
        </button>
        {onCancel ? (
          <button
            type="button"
            className={`btn-ghost px-3 py-1.5 text-xs ${FOCUS}`}
            disabled={busy}
            onClick={onCancel}
          >
            Cancel
          </button>
        ) : null}
      </div>
    </section>
  );
}

export interface CalibrationDoneResult {
  vector: CalibrationVector | null;
  summary: string | null;
  quickOverride: boolean;
}

export interface CalibrationWizardProps {
  api: PapersApi;
  paperId: string;
  start: CalibrationStart;
  onDone: (result: CalibrationDoneResult) => void | Promise<void>;
  onCancel?: () => void;
}

function humanizeDomain(value: string): string {
  return value
    .trim()
    .replace(/[_-]+/g, ' ')
    .replace(/\s+/g, ' ')
    .replace(/^\w/, (char) => char.toUpperCase());
}

function normalizeCustomDomain(value: string): string {
  return value
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '_')
    .replace(/^_+|_+$/g, '');
}

function stepHeading(step: CalibrationStep): string {
  switch (step.kind) {
    case 'goal':
      return 'What do you want from this paper?';
    case 'anchor_domains':
      return 'Which domains do you know cold?';
    case 'probe':
      return 'Predict what happens next';
    case 'counterfactual':
      return 'Counterfactual check';
    case 'feynman':
      return 'Explain it in one or two plain sentences';
    default:
      return step.title || 'Calibration';
  }
}

interface StepDraft {
  selectedGoal: PaperGoal | null;
  selectedDomains: string[];
  customDomains: string[];
  selectedOption: number | null;
  certainty: Certainty | null;
  feynmanText: string;
}

interface HistoryEntry {
  step: CalibrationStep;
  stepNumber: number;
  draft: StepDraft;
}

export function CalibrationWizard({
  api,
  paperId,
  start,
  onDone,
  onCancel,
}: CalibrationWizardProps) {
  const [step, setStep] = useState<CalibrationStep | null>(start.step);
  const [stepNumber, setStepNumber] = useState(Math.max(1, start.step?.index ?? 1));
  const [history, setHistory] = useState<HistoryEntry[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [selectedGoal, setSelectedGoal] = useState<PaperGoal | null>(null);
  const [chosenGoal, setChosenGoal] = useState<PaperGoal | null>(null);
  const [selectedDomains, setSelectedDomains] = useState<string[]>([]);
  const [chosenDomains, setChosenDomains] = useState<string[]>([]);
  const [customDomains, setCustomDomains] = useState<string[]>([]);
  const [domainInput, setDomainInput] = useState('');
  const [domainError, setDomainError] = useState<string | null>(null);
  const [selectedOption, setSelectedOption] = useState<number | null>(null);
  const [certainty, setCertainty] = useState<Certainty | null>(null);
  const [feynmanText, setFeynmanText] = useState('');

  const [quickOpen, setQuickOpen] = useState(false);
  const [quickBusy, setQuickBusy] = useState(false);
  const [quickError, setQuickError] = useState<string | null>(null);

  const [completed, setCompleted] = useState<CalibrationDoneResult | null>(null);
  // Back navigation is review-only: it points at a historical entry without
  // changing the live step that the backend expects next.
  const [reviewIndex, setReviewIndex] = useState<number | null>(null);
  const doneFiredRef = useRef(false);
  const lastAnswerRef = useRef<CalibrationAnswer | null>(null);
  const stepIdRef = useRef(step?.id ?? '');

  const reviewedEntry =
    reviewIndex !== null && reviewIndex >= 0 && reviewIndex < history.length
      ? history[reviewIndex]
      : null;
  const isReviewing = reviewedEntry !== null;
  const displayStep = reviewedEntry?.step ?? step;

  // Reset per-step answers whenever the live step changes.
  useEffect(() => {
    const nextId = step?.id ?? '';
    if (stepIdRef.current !== nextId) {
      stepIdRef.current = nextId;
      setSelectedOption(null);
      setCertainty(null);
      setFeynmanText('');
      setSelectedDomains([]);
      setCustomDomains([]);
      setDomainInput('');
      setDomainError(null);
      setError(null);
      lastAnswerRef.current = null;
    }
  }, [step?.id]);

  const seeds = displayStep?.anchorDomainSeeds.length
    ? displayStep.anchorDomainSeeds
    : start.anchorDomainSeeds;
  const suggestedExtras =
    displayStep?.kind === 'anchor_domains'
      ? displayStep.suggestedDomains
          .filter((domain) => !seeds.some((seed) => seed.domain === domain))
          .map((domain) => ({
            domain,
            label: humanizeDomain(domain),
            weight: null,
            source: 'suggested',
          }))
      : [];
  const allSeeds = [...seeds, ...suggestedExtras];

  const skipped = start.skippedConcepts.length
    ? start.skippedConcepts
    : (start.masteredSummary?.skipped ?? []);

  const totalEstimate =
    displayStep?.estimatedTotal ?? (start.estimatedTotal || start.maxSteps || 6);
  const displayStepNumber = reviewedEntry?.stepNumber ?? stepNumber;
  const progressPct =
    totalEstimate > 0
      ? Math.min(100, Math.round((displayStepNumber / totalEstimate) * 100))
      : 0;

  function fireDone(result: CalibrationDoneResult) {
    setCompleted(result);
    if (!doneFiredRef.current) {
      doneFiredRef.current = true;
      void onDone(result);
    }
  }

  async function submitAnswer(answer: CalibrationAnswer) {
    if (!step || busy || isReviewing) return;
    lastAnswerRef.current = answer;
    setBusy(true);
    setError(null);
    try {
      const result = await api.answerCalibration(
        paperId,
        start.calibrationId,
        step.id,
        answer,
      );
      if (result.done) {
        fireDone({
          vector: result.vector,
          summary: result.summary,
          quickOverride: false,
        });
        return;
      }
      if (result.nextStep) {
        const nextStep = result.nextStep;
        const currentDraft: StepDraft = {
          selectedGoal,
          selectedDomains,
          customDomains,
          selectedOption,
          certainty,
          feynmanText,
        };
        setHistory((prev) => [...prev, { step, stepNumber, draft: currentDraft }]);
        setStepNumber((prev) => (nextStep.index > prev ? nextStep.index : prev + 1));
        setStep(nextStep);
      } else {
        setError('The calibration returned no next step. Please retry.');
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not save that answer.');
    } finally {
      setBusy(false);
    }
  }

  function handleBack() {
    if (busy || history.length === 0) return;
    if (isReviewing) {
      setReviewIndex((current) =>
        current !== null && current > 0 ? current - 1 : current,
      );
      return;
    }
    setReviewIndex(history.length - 1);
  }

  function handleReturnToCurrent() {
    if (busy) return;
    setReviewIndex(null);
  }

  const keyboardStateRef = useRef({
    step: displayStep ?? null,
    busy,
    reviewing: isReviewing,
    completed,
    quickOpen,
    selectedGoal,
    selectedDomains,
    allSeeds,
    selectedOption,
    certainty,
    feynmanText,
    onCancel,
  });
  keyboardStateRef.current = {
    step: displayStep ?? null,
    busy,
    reviewing: isReviewing,
    completed,
    quickOpen,
    selectedGoal,
    selectedDomains,
    allSeeds,
    selectedOption,
    certainty,
    feynmanText,
    onCancel,
  };

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      const state = keyboardStateRef.current;
      if (state.completed || !state.step) return;

      if (event.key === 'Escape') {
        if (state.quickOpen) {
          event.preventDefault();
          setQuickOpen(false);
          setQuickError(null);
        } else if (state.onCancel && !state.busy) {
          event.preventDefault();
          state.onCancel();
        }
        return;
      }

      if (
        state.busy ||
        state.reviewing ||
        state.quickOpen ||
        event.metaKey ||
        event.ctrlKey ||
        event.altKey
      ) {
        return;
      }

      const target = event.target as HTMLElement | null;
      const tag = target?.tagName?.toLowerCase() ?? '';
      const isTextControl =
        tag === 'textarea' ||
        tag === 'select' ||
        Boolean(target?.isContentEditable) ||
        (tag === 'input' &&
          !['radio', 'checkbox'].includes((target as HTMLInputElement).type.toLowerCase()));
      if (isTextControl) return;

      if (event.key >= '1' && event.key <= '4') {
        const index = Number(event.key) - 1;
        if (state.step.kind === 'goal' && index < PAPER_GOAL_OPTIONS.length) {
          event.preventDefault();
          setSelectedGoal(PAPER_GOAL_OPTIONS[index].value);
        } else if (
          (state.step.kind === 'probe' || state.step.kind === 'counterfactual') &&
          index < state.step.options.length
        ) {
          event.preventDefault();
          setSelectedOption(index);
        } else if (state.step.kind === 'anchor_domains' && index < state.allSeeds.length) {
          event.preventDefault();
          toggleDomain(state.allSeeds[index].domain);
        }
        return;
      }

      if (event.key === 'Enter' && tag !== 'button' && tag !== 'a') {
        if (state.step.kind === 'goal' && state.selectedGoal) {
          event.preventDefault();
          setChosenGoal(state.selectedGoal);
          void submitAnswer({ goal: state.selectedGoal });
        } else if (state.step.kind === 'anchor_domains') {
          event.preventDefault();
          setChosenDomains(state.selectedDomains);
          void submitAnswer({ domains: state.selectedDomains });
        } else if (
          (state.step.kind === 'probe' || state.step.kind === 'counterfactual') &&
          state.selectedOption !== null &&
          state.certainty !== null
        ) {
          event.preventDefault();
          void submitAnswer({
            option_index: state.selectedOption,
            certainty: state.certainty,
          });
        }
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  });

  async function handleQuickConfirm(tier: DepthTier) {
    if (quickBusy) return;
    setQuickBusy(true);
    setQuickError(null);
    try {
      const result = await api.quickOverride(
        paperId,
        tier,
        chosenGoal ?? undefined,
        chosenDomains.length > 0 ? chosenDomains : undefined,
      );
      fireDone({
        vector: result.vector,
        summary: result.summary,
        quickOverride: true,
      });
    } catch (err) {
      setQuickError(err instanceof Error ? err.message : 'Quick override failed.');
    } finally {
      setQuickBusy(false);
    }
  }

  function toggleDomain(domain: string) {
    setSelectedDomains((current) =>
      current.includes(domain) ? current.filter((item) => item !== domain) : [...current, domain],
    );
  }

  function addCustomDomain() {
    const slug = normalizeCustomDomain(domainInput);
    if (!slug) {
      setDomainError('Enter a domain name to add.');
      return;
    }
    if (allSeeds.some((seed) => seed.domain === slug)) {
      setDomainError(null);
      setSelectedDomains((current) =>
        current.includes(slug) ? current : [...current, slug],
      );
      setDomainInput('');
      return;
    }
    setDomainError(null);
    setCustomDomains((current) =>
      current.includes(slug) ? current : [...current, slug],
    );
    setSelectedDomains((current) =>
      current.includes(slug) ? current : [...current, slug],
    );
    setDomainInput('');
  }

  if (completed) {
    const vector = completed.vector;
    const skipList = vector?.skipConcepts.length ? vector.skipConcepts : skipped.map((c) => c.title);
    return (
      <section
        className="card p-4 sm:p-5"
        aria-label="Calibration complete"
        data-testid="calibration-complete"
      >
        <h2 className="text-base font-semibold text-[var(--foreground)]">
          Calibration complete
        </h2>
        <p className="mt-1 text-sm text-[var(--muted)]">
          Calibration complete — building your explainer…
        </p>
        {vector ? (
          <div className="mt-3 space-y-2 text-sm">
            <div className="flex flex-wrap gap-1.5">
              <span className="rounded-full border border-potato-300/60 bg-potato-50 px-2.5 py-0.5 text-xs font-semibold text-potato-700 dark:bg-potato-900/30 dark:text-potato-300">
                Depth: {vector.depthTier.replace(/_/g, ' ')}
              </span>
              <span className="rounded-full border border-[var(--card-border)] px-2.5 py-0.5 text-xs">
                Goal: {vector.goal.replace(/_/g, ' ')}
              </span>
              {vector.anchorDomains.map((domain) => (
                <span
                  key={domain}
                  className="rounded-full border border-[var(--card-border)] px-2.5 py-0.5 text-xs"
                >
                  {humanizeDomain(domain)}
                </span>
              ))}
            </div>
            {vector.anchorDomains.length > 0 ? (
              <p className="text-xs text-[var(--muted)]">
                Anchor domains: {vector.anchorDomains.join(', ')}
              </p>
            ) : null}
            {skipList.length > 0 ? (
              <p className="text-xs text-[var(--muted)]">
                Mastered / skipped: {skipList.join(', ')}
              </p>
            ) : null}
            {vector.ioedFlags.length > 0 ? (
              <p className="text-xs text-amber-700 dark:text-amber-300">
                Confidence flags (IOED): {vector.ioedFlags.join(', ')}
              </p>
            ) : null}
            {vector.misconceptions.length > 0 ? (
              <p className="text-xs text-[var(--muted)]">
                Misconceptions noted: {vector.misconceptions.join('; ')}
              </p>
            ) : null}
          </div>
        ) : null}
        {completed.summary ? (
          <p className="mt-3 text-sm text-[var(--muted)]">{completed.summary}</p>
        ) : null}
      </section>
    );
  }

  if (!step) {
    return (
      <section className="card p-5 text-center" role="alert">
        <p className="text-sm text-[var(--foreground)]">
          This calibration has no remaining steps. Try starting it again.
        </p>
        {onCancel ? (
          <button
            type="button"
            className={`btn-secondary mt-3 px-4 py-1.5 text-xs ${FOCUS}`}
            onClick={onCancel}
          >
            Back
          </button>
        ) : null}
      </section>
    );
  }

  const activeStep: CalibrationStep = reviewedEntry ? reviewedEntry.step : step;
  const activeStepNumber = reviewedEntry ? reviewedEntry.stepNumber : stepNumber;
  const activeSelectedGoal = reviewedEntry ? reviewedEntry.draft.selectedGoal : selectedGoal;
  const activeSelectedDomains = reviewedEntry
    ? reviewedEntry.draft.selectedDomains
    : selectedDomains;
  const activeCustomDomains = reviewedEntry ? reviewedEntry.draft.customDomains : customDomains;
  const activeSelectedOption = reviewedEntry
    ? reviewedEntry.draft.selectedOption
    : selectedOption;
  const activeCertainty = reviewedEntry ? reviewedEntry.draft.certainty : certainty;
  const activeFeynmanText = reviewedEntry ? reviewedEntry.draft.feynmanText : feynmanText;
  const inputsDisabled = busy || isReviewing;
  const showBack = history.length > 0 && (!isReviewing || (reviewIndex ?? 0) > 0);
  const options = activeStep.options;
  const minLength = activeStep.minLength ?? 12;
  const canContinueProbe =
    !isReviewing && activeSelectedOption !== null && activeCertainty !== null && !busy;
  const canContinueFeynman =
    !isReviewing && activeFeynmanText.trim().length >= minLength && !busy;
  const conceptLabel = activeStep.conceptTitle || activeStep.conceptId;
  const secondaryQuestion =
    activeStep.question && activeStep.question !== activeStep.scenario
      ? activeStep.question
      : null;

  return (
    <div className="space-y-3" data-testid="calibration-wizard">
      {quickOpen ? (
        <QuickOverridePanel
          tiers={start.quickOverrideTiers}
          busy={quickBusy}
          error={quickError}
          onConfirm={handleQuickConfirm}
          onCancel={() => {
            setQuickOpen(false);
            setQuickError(null);
          }}
        />
      ) : null}

      <section className="card p-4 sm:p-5">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="min-w-0">
            <p className="text-xs font-semibold uppercase tracking-wide text-potato-600">
              Step {activeStepNumber} of ~{totalEstimate}
            </p>
            <h2 className="mt-1 text-base font-semibold text-[var(--foreground)]">
              {stepHeading(activeStep)}
            </h2>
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
            ⚡ Quick override: pick depth tier directly
          </button>
        </div>

        <div className="mt-3">
          <PaperProgressBar
            value={progressPct}
            label={`Calibration progress: step ${activeStepNumber} of about ${totalEstimate}`}
          />
        </div>

        {isReviewing ? (
          <div
            className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-800 dark:text-amber-200"
            role="status"
            data-testid="calibration-review-banner"
          >
            <span>
              Reviewing step {activeStepNumber} of ~{totalEstimate} — answers are read-only.
              Return to your current question to continue.
            </span>
            <button
              type="button"
              className={`btn-secondary px-3 py-1.5 text-xs ${FOCUS}`}
              disabled={busy}
              onClick={handleReturnToCurrent}
            >
              Return to current question
            </button>
          </div>
        ) : null}

        {skipped.length > 0 ? (
          <div
            className="mt-3 rounded-xl border border-emerald-500/25 bg-emerald-500/10 px-3 py-2"
            aria-label="Auto-skipped mastered concepts"
            data-testid="skipped-concepts"
          >
            <p className="text-[11px] font-semibold text-emerald-800 dark:text-emerald-200">
              Auto-skipped mastered concepts
            </p>
            <ul className="mt-1 flex flex-wrap gap-1.5">
              {skipped.map((concept) => (
                <li
                  key={concept.conceptId || concept.title}
                  className="inline-flex items-center gap-1 rounded-full border border-emerald-500/25 bg-[var(--card)] px-2 py-0.5 text-[11px] text-[var(--foreground)]"
                  title={concept.reason}
                >
                  <span>{concept.title}</span>
                  <span className="text-[var(--muted)]">· {concept.reason}</span>
                </li>
              ))}
            </ul>
            {start.masteredSummary?.summary ? (
              <p className="mt-1 text-[11px] text-[var(--muted)]">
                {start.masteredSummary.summary}
              </p>
            ) : null}
          </div>
        ) : null}

        <div className="mt-4">
          {activeStep.kind === 'goal' ? (
            <div>
              <p className="mb-2 text-sm text-[var(--muted)]">
                This sets the depth contract and which interactive widgets the explainer opens
                with.
              </p>
              <div
                role="group"
                aria-label="Learning goal"
                className="grid gap-2 sm:grid-cols-2"
              >
                {PAPER_GOAL_OPTIONS.map((option) => {
                  const selected = activeSelectedGoal === option.value;
                  return (
                    <button
                      key={option.value}
                      type="button"
                      aria-pressed={selected}
                      disabled={inputsDisabled}
                      onClick={() => setSelectedGoal(option.value)}
                      className={`rounded-xl border px-3 py-2.5 text-left text-sm transition-colors ${FOCUS} ${
                        selected
                          ? 'border-potato-400 bg-potato-50 dark:bg-potato-900/30'
                          : 'border-[var(--card-border)] bg-[var(--card)] hover:border-potato-300'
                      }`}
                    >
                      <span className="block font-semibold text-[var(--foreground)]">
                        {option.label}
                      </span>
                      <span className="mt-0.5 block text-xs text-[var(--muted)]">
                        {option.description}
                      </span>
                    </button>
                  );
                })}
              </div>
              <div className="mt-4 flex flex-wrap items-center gap-2">
                {showBack ? (
                  <button
                    type="button"
                    className={`btn-secondary px-3 py-2 text-sm ${FOCUS}`}
                    disabled={busy}
                    onClick={handleBack}
                  >
                    ← Back
                  </button>
                ) : null}
                <button
                  type="button"
                  className={`btn-primary px-4 py-2 text-sm ${FOCUS}`}
                  disabled={!activeSelectedGoal || busy || isReviewing}
                  onClick={() => {
                    if (!activeSelectedGoal || isReviewing) return;
                    setChosenGoal(activeSelectedGoal);
                    void submitAnswer({ goal: activeSelectedGoal });
                  }}
                >
                  {busy ? 'Saving…' : 'Continue'}
                </button>
                {onCancel ? (
                  <button
                    type="button"
                    className={`btn-ghost px-3 py-2 text-sm ${FOCUS}`}
                    disabled={busy}
                    onClick={onCancel}
                  >
                    Cancel
                  </button>
                ) : null}
              </div>
            </div>
          ) : null}

          {activeStep.kind === 'anchor_domains' ? (
            <div>
              <p className="mb-2 text-sm text-[var(--muted)]">
                Pick one or two domains you already know well. We use them as source domains
                for analogies and structural mappings.
              </p>
              {allSeeds.length > 0 ? (
                <div
                  role="group"
                  aria-label="Suggested anchor domains"
                  className="flex flex-wrap gap-2"
                >
                  {allSeeds.map((seed) => {
                    const selected = activeSelectedDomains.includes(seed.domain);
                    return (
                      <button
                        key={seed.domain}
                        type="button"
                        aria-pressed={selected}
                        disabled={inputsDisabled}
                        onClick={() => toggleDomain(seed.domain)}
                        className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1.5 text-xs font-medium transition-colors ${FOCUS} ${
                          selected
                            ? 'border-potato-400 bg-potato-50 text-potato-700 dark:bg-potato-900/30 dark:text-potato-300'
                            : 'border-[var(--card-border)] bg-[var(--card)] text-[var(--foreground)] hover:border-potato-300'
                        }`}
                      >
                        <span>{seed.label}</span>
                        <span className="rounded-full bg-[var(--background)] px-1.5 py-0.5 text-[10px] text-[var(--muted)]">
                          from {seed.source}
                        </span>
                      </button>
                    );
                  })}
                </div>
              ) : (
                <p className="text-xs text-[var(--muted)]">
                  No suggestions yet — add a domain below.
                </p>
              )}
              {activeCustomDomains.length > 0 ? (
                <div className="mt-2 flex flex-wrap gap-2" aria-label="Custom anchor domains">
                  {activeCustomDomains.map((domain) => {
                    const selected = activeSelectedDomains.includes(domain);
                    return (
                      <button
                        key={domain}
                        type="button"
                        aria-pressed={selected}
                        disabled={inputsDisabled}
                        onClick={() => toggleDomain(domain)}
                        className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1.5 text-xs font-medium transition-colors ${FOCUS} ${
                          selected
                            ? 'border-potato-400 bg-potato-50 text-potato-700 dark:bg-potato-900/30 dark:text-potato-300'
                            : 'border-[var(--card-border)] bg-[var(--card)] text-[var(--foreground)]'
                        }`}
                      >
                        {humanizeDomain(domain)}
                        <span className="text-[10px] text-[var(--muted)]">custom</span>
                      </button>
                    );
                  })}
                </div>
              ) : null}
              <div className="mt-3 flex flex-wrap items-center gap-2">
                <input
                  type="text"
                  aria-label="Add a custom domain"
                  placeholder="Add a domain (e.g. control theory)"
                  value={isReviewing ? '' : domainInput}
                  disabled={inputsDisabled}
                  onChange={(event) => {
                    if (isReviewing) return;
                    setDomainInput(event.target.value);
                    if (domainError) setDomainError(null);
                  }}
                  onKeyDown={(event) => {
                    if (isReviewing) return;
                    if (event.key === 'Enter') {
                      event.preventDefault();
                      addCustomDomain();
                    }
                  }}
                  className="input-field min-w-0 flex-1 text-sm"
                />
                <button
                  type="button"
                  className={`btn-secondary px-3 py-2 text-xs ${FOCUS}`}
                  disabled={inputsDisabled}
                  onClick={addCustomDomain}
                >
                  Add
                </button>
              </div>
              {domainError && !isReviewing ? (
                <p role="alert" className="mt-1 text-xs text-red-600 dark:text-red-300">
                  {domainError}
                </p>
              ) : null}
              <div className="mt-4 flex flex-wrap items-center gap-2">
                {showBack ? (
                  <button
                    type="button"
                    className={`btn-secondary px-3 py-2 text-sm ${FOCUS}`}
                    disabled={busy}
                    onClick={handleBack}
                  >
                    ← Back
                  </button>
                ) : null}
                <button
                  type="button"
                  className={`btn-primary px-4 py-2 text-sm ${FOCUS}`}
                  disabled={inputsDisabled}
                  onClick={() => {
                    if (isReviewing) return;
                    setChosenDomains(selectedDomains);
                    void submitAnswer({ domains: selectedDomains });
                  }}
                >
                  {busy ? 'Saving…' : 'Continue'}
                </button>
                <button
                  type="button"
                  className={`btn-secondary px-4 py-2 text-sm ${FOCUS}`}
                  disabled={inputsDisabled}
                  onClick={() => {
                    if (isReviewing) return;
                    setChosenDomains([]);
                    setSelectedDomains([]);
                    void submitAnswer({ domains: [] });
                  }}
                >
                  Skip for now
                </button>
                {onCancel ? (
                  <button
                    type="button"
                    className={`btn-ghost px-3 py-2 text-sm ${FOCUS}`}
                    disabled={busy}
                    onClick={onCancel}
                  >
                    Cancel
                  </button>
                ) : null}
              </div>
            </div>
          ) : null}

          {activeStep.kind === 'probe' || activeStep.kind === 'counterfactual' ? (
            <div>
              <div className="mb-2 flex flex-wrap items-center gap-1.5">
                {conceptLabel ? (
                  <span className="inline-flex items-center rounded-full border border-[var(--card-border)] bg-[var(--background)] px-2.5 py-0.5 text-[11px] font-semibold text-[var(--foreground)]">
                    {conceptLabel}
                  </span>
                ) : null}
                {activeStep.counterfactual || activeStep.kind === 'counterfactual' ? (
                  <span className="inline-flex items-center rounded-full border border-amber-500/40 bg-amber-500/10 px-2.5 py-0.5 text-[11px] font-semibold text-amber-800 dark:text-amber-200">
                    Counterfactual
                  </span>
                ) : null}
              </div>
              <div className="rounded-xl border border-[var(--card-border)] bg-[var(--background)] px-3 py-3 text-sm text-[var(--foreground)]">
                {activeStep.scenario ? <p>{activeStep.scenario}</p> : null}
                {secondaryQuestion ? (
                  <p className={activeStep.scenario ? 'mt-2 font-medium' : 'font-medium'}>
                    {secondaryQuestion}
                  </p>
                ) : !activeStep.scenario ? (
                  <p className="font-medium">
                    {activeStep.prompt ?? activeStep.title ?? 'Choose the best answer.'}
                  </p>
                ) : null}
                {activeStep.conceptDescription ? (
                  <p className="mt-2 text-xs text-[var(--muted)]">
                    {activeStep.conceptDescription}
                  </p>
                ) : null}
              </div>

              {options.length > 0 ? (
                <fieldset className="mt-3 space-y-2">
                  <legend className="sr-only">Answer options</legend>
                  {options.map((option, index) => {
                    const selected = activeSelectedOption === index;
                    return (
                      <label
                        key={`${index}-${option}`}
                        className={`flex cursor-pointer items-start gap-2.5 rounded-xl border px-3 py-2.5 text-sm transition-colors ${FOCUS} ${
                          selected
                            ? 'border-potato-400 bg-potato-50 dark:bg-potato-900/30'
                            : 'border-[var(--card-border)] bg-[var(--card)] hover:border-potato-300'
                        }`}
                      >
                        <input
                          type="radio"
                          name={`probe-option-${activeStep.id}`}
                          value={index}
                          checked={selected}
                          disabled={inputsDisabled}
                          onChange={() => setSelectedOption(index)}
                          className="mt-0.5 accent-potato-500"
                        />
                        <span className="min-w-0">
                          <span className="mr-1.5 font-semibold text-[var(--muted)]">
                            {String.fromCharCode(65 + index)}.
                          </span>
                          <span className="text-[var(--foreground)]">{option}</span>
                        </span>
                      </label>
                    );
                  })}
                </fieldset>
              ) : (
                <p className="mt-3 text-xs text-[var(--muted)]">
                  No answer options were provided for this probe.
                </p>
              )}

              <div className="mt-4">
                <p className="mb-1.5 text-xs font-semibold text-[var(--foreground)]">
                  How sure are you?
                </p>
                <div role="group" aria-label="Answer certainty" className="flex flex-wrap gap-2">
                  {CERTAINTY_OPTIONS.map((option) => {
                    const selected = activeCertainty === option.value;
                    return (
                      <button
                        key={option.value}
                        type="button"
                        aria-pressed={selected}
                        disabled={inputsDisabled}
                        title={option.hint}
                        onClick={() => setCertainty(option.value)}
                        className={`btn-secondary px-3 py-1.5 text-xs ${FOCUS} ${
                          selected ? 'border-potato-400 bg-potato-50 dark:bg-potato-900/30' : ''
                        }`}
                      >
                        {option.label}
                      </button>
                    );
                  })}
                </div>
                <p className="mt-1.5 text-[11px] text-[var(--muted)]">
                  {activeStep.hint ||
                    'Confidence calibrates mastery: a confident answer can skip a concept, while a confident mistake flags a misconception to revisit. Guess is always safe.'}
                </p>
              </div>

              <div className="mt-4 flex flex-wrap items-center gap-2">
                {showBack ? (
                  <button
                    type="button"
                    className={`btn-secondary px-3 py-2 text-sm ${FOCUS}`}
                    disabled={busy}
                    onClick={handleBack}
                  >
                    ← Back
                  </button>
                ) : null}
                <button
                  type="button"
                  className={`btn-primary px-4 py-2 text-sm ${FOCUS}`}
                  disabled={!canContinueProbe}
                  onClick={() => {
                    if (
                      isReviewing ||
                      activeSelectedOption === null ||
                      activeCertainty === null
                    ) {
                      return;
                    }
                    void submitAnswer({
                      option_index: activeSelectedOption,
                      certainty: activeCertainty,
                    });
                  }}
                >
                  {busy ? 'Saving…' : 'Continue'}
                </button>
                {onCancel ? (
                  <button
                    type="button"
                    className={`btn-ghost px-3 py-2 text-sm ${FOCUS}`}
                    disabled={busy}
                    onClick={onCancel}
                  >
                    Cancel
                  </button>
                ) : null}
              </div>
            </div>
          ) : null}

          {activeStep.kind === 'feynman' ? (
            <div>
              <div className="mb-2 flex flex-wrap items-center gap-1.5">
                {conceptLabel ? (
                  <span className="inline-flex items-center rounded-full border border-[var(--card-border)] bg-[var(--background)] px-2.5 py-0.5 text-[11px] font-semibold text-[var(--foreground)]">
                    {conceptLabel}
                  </span>
                ) : null}
              </div>
              <p className="mb-2 text-sm text-[var(--muted)]">
                {activeStep.prompt ||
                  activeStep.question ||
                  'Explain the idea in one or two plain-language sentences, as if teaching a friend.'}
              </p>
              <label className="block">
                <span className="label">Your explanation</span>
                <textarea
                  aria-label="Your explanation"
                  rows={4}
                  value={activeFeynmanText}
                  disabled={inputsDisabled}
                  onChange={(event) => setFeynmanText(event.target.value)}
                  placeholder="In your own words…"
                  className="input-field min-h-[7rem] resize-y text-sm"
                />
              </label>
              <p className="mt-1 text-[11px] text-[var(--muted)]">
                At least {minLength} characters ({activeFeynmanText.trim().length}/{minLength}). A
                short plain-language sentence is enough.
              </p>
              <div className="mt-4 flex flex-wrap items-center gap-2">
                {showBack ? (
                  <button
                    type="button"
                    className={`btn-secondary px-3 py-2 text-sm ${FOCUS}`}
                    disabled={busy}
                    onClick={handleBack}
                  >
                    ← Back
                  </button>
                ) : null}
                <button
                  type="button"
                  className={`btn-primary px-4 py-2 text-sm ${FOCUS}`}
                  disabled={!canContinueFeynman}
                  onClick={() => {
                    if (isReviewing) return;
                    void submitAnswer({ text: activeFeynmanText.trim() });
                  }}
                >
                  {busy ? 'Saving…' : 'Continue'}
                </button>
                <button
                  type="button"
                  className={`btn-secondary px-4 py-2 text-sm ${FOCUS}`}
                  disabled={inputsDisabled}
                  onClick={() => {
                    if (isReviewing) return;
                    void submitAnswer({ skipped: true });
                  }}
                >
                  Skip
                </button>
                {onCancel ? (
                  <button
                    type="button"
                    className={`btn-ghost px-3 py-2 text-sm ${FOCUS}`}
                    disabled={busy}
                    onClick={onCancel}
                  >
                    Cancel
                  </button>
                ) : null}
              </div>
            </div>
          ) : null}
        </div>

        {error && !isReviewing ? (
          <div
            role="alert"
            className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-red-500/30 bg-red-500/10 px-3 py-2 text-sm text-red-700 dark:text-red-300"
          >
            <span>{error}</span>
            <button
              type="button"
              className={`btn-secondary px-3 py-1 text-xs ${FOCUS}`}
              disabled={busy}
              onClick={() => {
                if (lastAnswerRef.current) void submitAnswer(lastAnswerRef.current);
              }}
            >
              Retry
            </button>
          </div>
        ) : null}
      </section>
    </div>
  );
}
