import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { GoalCard } from './GoalCard';
import { makeGoal } from './fixtures';

afterEach(cleanup);

describe('GoalCard', () => {
  it('shows the goal, why, progress, next milestone, and timing', () => {
    render(<GoalCard goal={makeGoal()} />);

    expect(screen.getByText('Ship the example project')).toBeInTheDocument();
    expect(screen.getByText('It makes the workflow real.')).toBeInTheDocument();
    expect(screen.getByText('1 year')).toBeInTheDocument();
    expect(screen.getByText('50%')).toBeInTheDocument();
    expect(screen.getByText('1/2 milestones')).toBeInTheDocument();
    expect(screen.getByText('Draft the plan')).toBeInTheDocument();
    expect(screen.getByText('3 days left')).toBeInTheDocument();
    expect(screen.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '50');
    expect(screen.getByRole('link', { name: 'Open detail' })).toHaveAttribute(
      'href',
      '/polestar/goal?id=goal_1',
    );
  });

  it('shows overdue days and a paused status', () => {
    render(
      <GoalCard
        goal={makeGoal({ daysRemaining: -2, status: 'paused', nextMilestone: null })}
      />,
    );

    expect(screen.getByText('2 days overdue')).toBeInTheDocument();
    expect(screen.getByText('Paused')).toBeInTheDocument();
    expect(screen.getByText('No pending milestone')).toBeInTheDocument();
  });

  it('asks the parent to open the progress composer', () => {
    const onLogProgress = vi.fn();
    render(<GoalCard goal={makeGoal()} onLogProgress={onLogProgress} />);

    fireEvent.click(screen.getByRole('button', { name: 'Log progress' }));

    expect(onLogProgress).toHaveBeenCalledWith(makeGoal());
  });
});
