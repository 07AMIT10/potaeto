import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ProgressComposer } from './ProgressComposer';
import { makeGoal, makeMilestone } from './fixtures';

afterEach(cleanup);

describe('ProgressComposer', () => {
  it('requires a note', async () => {
    const onSubmit = vi.fn();
    render(<ProgressComposer goal={makeGoal()} onSubmit={onSubmit} />);

    fireEvent.submit(
      screen.getByRole('form', { name: 'Log progress for Ship the example project' }),
    );

    expect(screen.getByRole('alert')).toHaveTextContent(
      'Write a sentence about what happened.',
    );
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it('submits the note, date, amount, unit, and milestone', async () => {
    const onSubmit = vi.fn();
    render(
      <ProgressComposer
        goal={makeGoal()}
        milestones={[
          makeMilestone({ id: 'ms_1', title: 'Draft the plan' }),
          makeMilestone({ id: 'ms_2', title: 'Review it', status: 'done' }),
        ]}
        onSubmit={onSubmit}
      />,
    );

    expect(screen.getByLabelText('Date')).toHaveValue(
      new Date().toISOString().slice(0, 10),
    );

    fireEvent.change(screen.getByLabelText('What happened?'), {
      target: { value: '  Wrote two pages.  ' },
    });
    fireEvent.change(screen.getByLabelText('Date'), {
      target: { value: '2026-11-20' },
    });
    fireEvent.change(screen.getByLabelText('Amount'), {
      target: { value: '2.5' },
    });
    fireEvent.change(screen.getByLabelText('Unit'), {
      target: { value: 'pages' },
    });
    fireEvent.change(screen.getByLabelText('Milestone (optional)'), {
      target: { value: 'ms_1' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save progress' }));

    expect(onSubmit).toHaveBeenCalledWith({
      note: 'Wrote two pages.',
      occurredOn: '2026-11-20',
      delta: 2.5,
      metric: 'pages',
      milestoneId: 'ms_1',
      source: 'manual',
    });
  });

  it('falls back to a delta of one when the amount is not a number', async () => {
    const onSubmit = vi.fn();
    render(<ProgressComposer goal={makeGoal()} onSubmit={onSubmit} />);

    fireEvent.change(screen.getByLabelText('What happened?'), {
      target: { value: 'A small step.' },
    });
    fireEvent.change(screen.getByLabelText('Amount'), {
      target: { value: '' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save progress' }));

    expect(onSubmit).toHaveBeenCalledWith(
      expect.objectContaining({ delta: 1, metric: null, milestoneId: null }),
    );
  });

  it('shows busy and error states', () => {
    render(
      <ProgressComposer
        goal={makeGoal()}
        onSubmit={vi.fn()}
        busy
        error="Could not save"
      />,
    );

    expect(screen.getByRole('button', { name: 'Saving…' })).toBeDisabled();
    expect(screen.getByRole('alert')).toHaveTextContent('Could not save');
  });
});
