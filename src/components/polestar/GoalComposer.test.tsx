import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { GoalComposer } from './GoalComposer';
import { makeGoal } from './fixtures';

afterEach(cleanup);

describe('GoalComposer', () => {
  it('requires a title', async () => {
    const onSubmit = vi.fn();
    render(<GoalComposer onSubmit={onSubmit} />);

    fireEvent.submit(screen.getByRole('form', { name: 'New goal' }));

    expect(screen.getByRole('alert')).toHaveTextContent('Give the goal a title.');
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it('submits title, why, horizon, target date, and parent', async () => {
    const onSubmit = vi.fn();
    render(
      <GoalComposer
        onSubmit={onSubmit}
        parents={[makeGoal({ id: 'goal_parent', title: 'Parent goal' })]}
      />,
    );

    fireEvent.change(screen.getByLabelText('Title'), {
      target: { value: '  Ship the example project  ' },
    });
    fireEvent.change(screen.getByLabelText('Why'), {
      target: { value: 'It makes the workflow real.' },
    });
    fireEvent.change(screen.getByLabelText('Horizon'), {
      target: { value: 'quarter' },
    });
    fireEvent.change(screen.getByLabelText('Target date'), {
      target: { value: '2026-12-01' },
    });
    fireEvent.change(screen.getByLabelText('Parent goal (optional)'), {
      target: { value: 'goal_parent' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Create goal' }));

    expect(onSubmit).toHaveBeenCalledWith({
      title: 'Ship the example project',
      why: 'It makes the workflow real.',
      horizon: 'quarter',
      targetDate: '2026-12-01',
      parentId: 'goal_parent',
    });
  });

  it('clears optional values', async () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    render(<GoalComposer onSubmit={onSubmit} />);

    fireEvent.change(screen.getByLabelText('Title'), {
      target: { value: 'A goal' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Create goal' }));

    expect(onSubmit).toHaveBeenCalledWith({
      title: 'A goal',
      why: '',
      horizon: '1y',
      targetDate: null,
      parentId: null,
    });
  });

  it('shows the busy state and server error', () => {
    render(
      <GoalComposer onSubmit={vi.fn()} busy error="Server said no" />,
    );

    expect(screen.getByRole('button', { name: 'Creating…' })).toBeDisabled();
    expect(screen.getByRole('alert')).toHaveTextContent('Server said no');
  });
});
