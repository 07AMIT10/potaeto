import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { CalibrationWizard } from './CalibrationWizard';
import type { PapersApi } from '@/modules/papers/lib/api';
import {
  DEPTH_TIER_OPTIONS,
  type CalibrationStart,
  type CalibrationStep,
  type CalibrationVector,
  type CalibrationAnswerResult,
} from '@/modules/papers/lib/types';

afterEach(() => cleanup());

function makeStep(overrides: Partial<CalibrationStep> = {}): CalibrationStep {
  return {
    id: 'step-1',
    kind: 'goal',
    index: 1,
    maxSteps: 5,
    estimatedTotal: 4,
    title: null,
    prompt: null,
    anchorDomainSeeds: [],
    suggestedDomains: [],
    conceptId: null,
    conceptTitle: null,
    conceptDescription: null,
    scenario: null,
    question: null,
    options: [],
    counterfactual: false,
    hint: null,
    minLength: null,
    ...overrides,
  };
}

function makeStart(overrides: Partial<CalibrationStart> = {}): CalibrationStart {
  return {
    calibrationId: 'cal1',
    step: makeStep(),
    estimatedTotal: 4,
    maxSteps: 5,
    skippedConcepts: [],
    masteredSummary: null,
    anchorDomainSeeds: [],
    quickOverrideTiers: DEPTH_TIER_OPTIONS.map((option) => ({
      id: option.value,
      label: option.label,
      description: option.description,
    })),
    includeJournal: false,
    dag: [],
    ...overrides,
  };
}

function makeVector(overrides: Partial<CalibrationVector> = {}): CalibrationVector {
  return {
    goal: 'first_principles',
    depthTier: 'practitioner',
    anchorDomains: ['control_theory'],
    dagMastery: {},
    skipConcepts: ['kl_divergence'],
    ioedFlags: ['attention'],
    misconceptions: ['confused Q and K'],
    quickOverride: false,
    calibratedAt: '2026-01-02T00:00:00Z',
    ...overrides,
  };
}

describe('CalibrationWizard', () => {
  it('selects a goal, submits {goal}, and advances to the next step', async () => {
    const answerCalibration = vi.fn().mockResolvedValue({
      done: false,
      nextStep: makeStep({
        id: 'domains-step',
        kind: 'anchor_domains',
        index: 2,
        anchorDomainSeeds: [
          { domain: 'control_theory', label: 'Control theory', weight: 0.8, source: 'memories' },
        ],
      }),
      vector: null,
      summary: null,
    } satisfies CalibrationAnswerResult);
    const api = { answerCalibration, quickOverride: vi.fn() } as unknown as PapersApi;
    const onDone = vi.fn();

    render(
      <CalibrationWizard
        api={api}
        paperId="p1"
        start={makeStart({
          skippedConcepts: [
            {
              conceptId: 'kl',
              title: 'KL divergence',
              reason: 'Mastered · retrievability 91%',
              stage: 'working',
              retrievability: 0.91,
            },
          ],
        })}
        onDone={onDone}
      />,
    );

    expect(screen.getByText(/Step 1 of ~4/)).toBeInTheDocument();
    expect(screen.getByTestId('skipped-concepts')).toHaveTextContent('KL divergence');

    const continueButton = screen.getByRole('button', { name: /^continue$/i });
    expect(continueButton).toBeDisabled();

    fireEvent.click(screen.getByRole('button', { name: /first-principles derivation/i }));
    expect(continueButton).not.toBeDisabled();
    fireEvent.click(continueButton);

    await waitFor(() =>
      expect(answerCalibration).toHaveBeenCalledWith('p1', 'cal1', 'step-1', {
        goal: 'first_principles',
      }),
    );
    expect(await screen.findByText('Which domains do you know cold?')).toBeInTheDocument();
    expect(screen.getByText(/Step 2 of ~4/)).toBeInTheDocument();
    expect(onDone).not.toHaveBeenCalled();
  });

  it('selects seed chips, adds a custom anchor domain, and reports the completed vector', async () => {
    const vector = makeVector();
    const answerCalibration = vi.fn().mockResolvedValue({
      done: true,
      nextStep: null,
      vector,
      summary: 'Ready to build.',
    } satisfies CalibrationAnswerResult);
    const api = { answerCalibration, quickOverride: vi.fn() } as unknown as PapersApi;
    const onDone = vi.fn();

    render(
      <CalibrationWizard
        api={api}
        paperId="p1"
        start={makeStart({
          step: makeStep({
            id: 'domains-step',
            kind: 'anchor_domains',
            anchorDomainSeeds: [
              { domain: 'control_theory', label: 'Control theory', weight: 0.8, source: 'memories' },
              { domain: 'distributed_systems', label: 'Distributed systems', weight: 0.5, source: 'notes' },
            ],
          }),
          anchorDomainSeeds: [
            { domain: 'control_theory', label: 'Control theory', weight: 0.8, source: 'memories' },
          ],
        })}
        onDone={onDone}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Control theory.*from memories/i }));
    expect(
      screen.getByRole('button', { name: /Control theory.*from memories/i }),
    ).toHaveAttribute('aria-pressed', 'true');
    expect(
      screen.getByRole('button', { name: /Distributed systems.*from notes/i }),
    ).toHaveAttribute('aria-pressed', 'false');

    const input = screen.getByLabelText(/add a custom domain/i);
    fireEvent.change(input, { target: { value: 'Bayesian Statistics' } });
    fireEvent.click(screen.getByRole('button', { name: /^add$/i }));
    expect(screen.getByRole('button', { name: /Bayesian Statistics.*custom/i })).toHaveAttribute(
      'aria-pressed',
      'true',
    );

    fireEvent.click(screen.getByRole('button', { name: /^continue$/i }));

    await waitFor(() =>
      expect(answerCalibration).toHaveBeenCalledWith('p1', 'cal1', 'domains-step', {
        domains: ['control_theory', 'bayesian_statistics'],
      }),
    );
    await waitFor(() =>
      expect(onDone).toHaveBeenCalledWith({
        vector,
        summary: 'Ready to build.',
        quickOverride: false,
      }),
    );
    expect(onDone).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId('calibration-complete')).toHaveTextContent(
      'Calibration complete — building your explainer…',
    );
    expect(screen.getByTestId('calibration-complete')).toHaveTextContent('Depth: practitioner');
    expect(screen.getByTestId('calibration-complete')).toHaveTextContent(
      'Confidence flags (IOED): attention',
    );
  });

  it('requires both an option and a certainty before submitting a counterfactual probe', async () => {
    const answerCalibration = vi.fn().mockResolvedValue({
      done: true,
      nextStep: null,
      vector: makeVector(),
      summary: null,
    } satisfies CalibrationAnswerResult);
    const api = { answerCalibration, quickOverride: vi.fn() } as unknown as PapersApi;
    const onDone = vi.fn();

    render(
      <CalibrationWizard
        api={api}
        paperId="p1"
        start={makeStart({
          step: makeStep({
            id: 'probe-1',
            kind: 'counterfactual',
            index: 3,
            conceptId: 'kl_divergence',
            conceptTitle: 'KL divergence',
            scenario: 'You swap the direction of the KL term in the objective.',
            question: 'What happens to the learned distribution?',
            options: [
              'It becomes mode-covering',
              'It becomes mode-seeking',
              'The gradient vanishes',
              'Nothing changes',
            ],
            counterfactual: true,
          }),
        })}
        onDone={onDone}
      />,
    );

    expect(screen.getByText(/Step 3 of ~4/)).toBeInTheDocument();
    expect(screen.getByText('Counterfactual')).toBeInTheDocument();
    expect(screen.getAllByText('KL divergence').length).toBeGreaterThan(0);
    expect(
      screen.getByText('You swap the direction of the KL term in the objective.'),
    ).toBeInTheDocument();

    const continueButton = screen.getByRole('button', { name: /^continue$/i });
    expect(continueButton).toBeDisabled();

    fireEvent.click(screen.getByRole('radio', { name: /B\.\s*It becomes mode-seeking/i }));
    expect(continueButton).toBeDisabled();

    fireEvent.click(screen.getByRole('button', { name: /somewhat sure/i }));
    expect(continueButton).not.toBeDisabled();

    fireEvent.click(continueButton);

    await waitFor(() =>
      expect(answerCalibration).toHaveBeenCalledWith('p1', 'cal1', 'probe-1', {
        option_index: 1,
        certainty: 'somewhat_sure',
      }),
    );
    await waitFor(() => expect(onDone).toHaveBeenCalledTimes(1));
  });

  it('supports the quick override depth-tier path without answering probes', async () => {
    const vector = makeVector({
      goal: 'overview',
      depthTier: 'practitioner',
      quickOverride: true,
    });
    const quickOverride = vi.fn().mockResolvedValue({
      done: true,
      nextStep: null,
      vector,
      summary: 'Override applied.',
    } satisfies CalibrationAnswerResult);
    const answerCalibration = vi.fn();
    const api = { answerCalibration, quickOverride } as unknown as PapersApi;
    const onDone = vi.fn();

    render(
      <CalibrationWizard
        api={api}
        paperId="p1"
        start={makeStart()}
        onDone={onDone}
      />,
    );

    fireEvent.click(
      screen.getByRole('button', { name: /Quick override: pick depth tier directly/i }),
    );
    expect(screen.getByTestId('quick-override-panel')).toBeInTheDocument();
    const confirmButton = screen.getByRole('button', { name: /Use this depth tier/i });
    expect(confirmButton).toBeDisabled();

    fireEvent.click(screen.getByRole('radio', { name: /Practitioner/i }));
    expect(confirmButton).not.toBeDisabled();
    fireEvent.click(confirmButton);

    await waitFor(() =>
      expect(quickOverride).toHaveBeenCalledWith('p1', 'practitioner', undefined, undefined),
    );
    await waitFor(() =>
      expect(onDone).toHaveBeenCalledWith({
        vector,
        summary: 'Override applied.',
        quickOverride: true,
      }),
    );
    expect(answerCalibration).not.toHaveBeenCalled();
    expect(screen.getByTestId('calibration-complete')).toHaveTextContent(
      'Calibration complete — building your explainer…',
    );
  });

  it('shows an inline retryable error when saving an answer fails', async () => {
    const answerCalibration = vi
      .fn()
      .mockRejectedValueOnce(new Error('Network down'))
      .mockResolvedValueOnce({
        done: true,
        nextStep: null,
        vector: makeVector(),
        summary: null,
      } satisfies CalibrationAnswerResult);
    const api = { answerCalibration, quickOverride: vi.fn() } as unknown as PapersApi;
    const onDone = vi.fn();

    render(
      <CalibrationWizard api={api} paperId="p1" start={makeStart()} onDone={onDone} />,
    );

    fireEvent.click(screen.getByRole('button', { name: /intuitive overview/i }));
    fireEvent.click(screen.getByRole('button', { name: /^continue$/i }));

    expect(await screen.findByText('Network down')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /^retry$/i }));
    await waitFor(() => expect(answerCalibration).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(onDone).toHaveBeenCalledTimes(1));
  });

  it('sends { skipped: true } when skipping a Feynman step', async () => {
    const answerCalibration = vi.fn().mockResolvedValue({
      done: true,
      nextStep: null,
      vector: makeVector(),
      summary: null,
    } satisfies CalibrationAnswerResult);
    const api = { answerCalibration, quickOverride: vi.fn() } as unknown as PapersApi;
    const onDone = vi.fn();

    render(
      <CalibrationWizard
        api={api}
        paperId="p1"
        start={makeStart({
          step: makeStep({
            id: 'feynman-1',
            kind: 'feynman',
            index: 4,
            conceptId: 'softmax',
            conceptTitle: 'Softmax',
          }),
        })}
        onDone={onDone}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /^skip$/i }));
    await waitFor(() =>
      expect(answerCalibration).toHaveBeenCalledWith('p1', 'cal1', 'feynman-1', {
        skipped: true,
      }),
    );
    await waitFor(() => expect(onDone).toHaveBeenCalledTimes(1));
  });

  it('supports review-only Back navigation, return to current, and keyboard shortcuts (1-4, Enter, Esc)', async () => {
    const answerCalibration = vi
      .fn()
      .mockResolvedValueOnce({
        done: false,
        nextStep: makeStep({
          id: 'probe-2',
          kind: 'probe',
          index: 2,
          conceptTitle: 'Attention',
          options: ['Option one', 'Option two', 'Option three', 'Option four'],
        }),
        vector: null,
        summary: null,
      } satisfies CalibrationAnswerResult);
    const api = { answerCalibration, quickOverride: vi.fn() } as unknown as PapersApi;
    const onDone = vi.fn();
    const onCancel = vi.fn();

    render(
      <CalibrationWizard
        api={api}
        paperId="p1"
        start={makeStart()}
        onDone={onDone}
        onCancel={onCancel}
      />,
    );

    // Select goal option 2 via keyboard and submit with Enter.
    fireEvent.keyDown(window, { key: '2' });
    fireEvent.keyDown(window, { key: 'Enter' });

    await waitFor(() =>
      expect(answerCalibration).toHaveBeenCalledWith('p1', 'cal1', 'step-1', {
        goal: 'first_principles',
      }),
    );
    expect(await screen.findByText('Predict what happens next')).toBeInTheDocument();

    // Select probe option 3 with key "3".
    fireEvent.keyDown(window, { key: '3' });
    expect(screen.getByRole('radio', { name: /C\.\s*Option three/i })).toBeChecked();

    // Step back to goal step: previous selection is restored read-only.
    fireEvent.click(screen.getByRole('button', { name: /back/i }));
    expect(await screen.findByText('What do you want from this paper?')).toBeInTheDocument();
    expect(screen.getByTestId('calibration-review-banner')).toHaveTextContent(/read-only/i);
    expect(
      screen.getByRole('button', { name: /first-principles derivation/i }),
    ).toHaveAttribute('aria-pressed', 'true');
    expect(
      screen.getByRole('button', { name: /first-principles derivation/i }),
    ).toBeDisabled();
    const reviewContinue = screen.getByRole('button', { name: /^continue$/i });
    expect(reviewContinue).toBeDisabled();

    // Neither clicks nor keyboard shortcuts can submit the historical step.
    fireEvent.click(reviewContinue);
    fireEvent.keyDown(window, { key: '3' });
    fireEvent.keyDown(window, { key: 'Enter' });
    expect(answerCalibration).toHaveBeenCalledTimes(1);

    // Return to the live probe step: live draft selection is preserved.
    fireEvent.click(screen.getByRole('button', { name: /return to current question/i }));
    expect(screen.queryByTestId('calibration-review-banner')).not.toBeInTheDocument();
    expect(await screen.findByText('Predict what happens next')).toBeInTheDocument();
    expect(screen.getByRole('radio', { name: /C\.\s*Option three/i })).toBeChecked();

    // Escape triggers onCancel when quick override is closed.
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it('reviews repeated Back history and preserves the current live step and submission id', async () => {
    const answerCalibration = vi
      .fn()
      .mockResolvedValueOnce({
        done: false,
        nextStep: makeStep({
          id: 'probe-2',
          kind: 'probe',
          index: 2,
          conceptTitle: 'Attention',
          options: ['Option one', 'Option two', 'Option three', 'Option four'],
        }),
        vector: null,
        summary: null,
      } satisfies CalibrationAnswerResult)
      .mockResolvedValueOnce({
        done: false,
        nextStep: makeStep({
          id: 'probe-3',
          kind: 'probe',
          index: 3,
          conceptTitle: 'Positional encoding',
          options: ['Alpha', 'Beta', 'Gamma', 'Delta'],
        }),
        vector: null,
        summary: null,
      } satisfies CalibrationAnswerResult)
      .mockResolvedValueOnce({
        done: true,
        nextStep: null,
        vector: makeVector(),
        summary: null,
      } satisfies CalibrationAnswerResult);
    const api = { answerCalibration, quickOverride: vi.fn() } as unknown as PapersApi;
    const onDone = vi.fn();

    render(
      <CalibrationWizard api={api} paperId="p1" start={makeStart()} onDone={onDone} />,
    );

    // Step 1: goal.
    fireEvent.click(screen.getByRole('button', { name: /first-principles derivation/i }));
    fireEvent.click(screen.getByRole('button', { name: /^continue$/i }));
    await waitFor(() =>
      expect(answerCalibration).toHaveBeenNthCalledWith(1, 'p1', 'cal1', 'step-1', {
        goal: 'first_principles',
      }),
    );

    // Step 2: probe.
    expect(await screen.findByText('Attention')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('radio', { name: /B\.\s*Option two/i }));
    fireEvent.click(screen.getByRole('button', { name: /somewhat sure/i }));
    fireEvent.click(screen.getByRole('button', { name: /^continue$/i }));
    await waitFor(() =>
      expect(answerCalibration).toHaveBeenNthCalledWith(2, 'p1', 'cal1', 'probe-2', {
        option_index: 1,
        certainty: 'somewhat_sure',
      }),
    );

    // Step 3 (live): choose an answer but do not submit yet.
    expect(await screen.findByText('Positional encoding')).toBeInTheDocument();
    expect(screen.getByText(/Step 3 of ~4/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('radio', { name: /D\.\s*Delta/i }));

    // Back twice: review probe-2, then goal step 1. Both are read-only.
    fireEvent.click(screen.getByRole('button', { name: /back/i }));
    expect(screen.getByTestId('calibration-review-banner')).toHaveTextContent(/step 2 of ~4/i);
    expect(screen.getByText('Attention')).toBeInTheDocument();
    expect(screen.getByRole('radio', { name: /B\.\s*Option two/i })).toBeChecked();
    expect(screen.getByRole('radio', { name: /B\.\s*Option two/i })).toBeDisabled();
    const reviewSubmit = screen.getByRole('button', { name: /^continue$/i });
    expect(reviewSubmit).toBeDisabled();
    fireEvent.click(reviewSubmit);
    expect(answerCalibration).toHaveBeenCalledTimes(2);

    fireEvent.click(screen.getByRole('button', { name: /back/i }));
    expect(screen.getByTestId('calibration-review-banner')).toHaveTextContent(/step 1 of ~4/i);
    expect(screen.getByText('What do you want from this paper?')).toBeInTheDocument();
    expect(
      screen.getByRole('button', { name: /first-principles derivation/i }),
    ).toBeDisabled();
    expect(screen.queryByRole('button', { name: /back/i })).not.toBeInTheDocument();
    expect(answerCalibration).toHaveBeenCalledTimes(2);

    // Returning restores the live step 3 draft, and submitting uses probe-3.
    fireEvent.click(screen.getByRole('button', { name: /return to current question/i }));
    expect(screen.queryByTestId('calibration-review-banner')).not.toBeInTheDocument();
    expect(screen.getByText('Positional encoding')).toBeInTheDocument();
    expect(screen.getByText(/Step 3 of ~4/)).toBeInTheDocument();
    expect(screen.getByRole('radio', { name: /D\.\s*Delta/i })).toBeChecked();
    expect(screen.getByRole('radio', { name: /D\.\s*Delta/i })).not.toBeDisabled();

    fireEvent.click(screen.getByRole('button', { name: /somewhat sure/i }));
    fireEvent.click(screen.getByRole('button', { name: /^continue$/i }));
    await waitFor(() =>
      expect(answerCalibration).toHaveBeenNthCalledWith(3, 'p1', 'cal1', 'probe-3', {
        option_index: 3,
        certainty: 'somewhat_sure',
      }),
    );
    expect(answerCalibration).toHaveBeenCalledTimes(3);
    expect(answerCalibration.mock.calls.slice(2).map((call) => call[2])).toEqual(['probe-3']);
    await waitFor(() => expect(onDone).toHaveBeenCalledTimes(1));
  });
});
