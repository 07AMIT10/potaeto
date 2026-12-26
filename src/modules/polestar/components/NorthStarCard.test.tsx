import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { NorthStarCard } from './NorthStarCard';
import { makeGoal, makeMilestone } from './fixtures';

afterEach(cleanup);

describe('NorthStarCard', () => {
  it('shows at most three active goals with progress and next steps', () => {
    const goals = [
      makeGoal({ id: 'goal_1', title: 'First goal', progressPct: 10 }),
      makeGoal({ id: 'goal_2', title: 'Second goal', progressPct: 50 }),
      makeGoal({
        id: 'goal_3',
        title: 'Third goal',
        progressPct: 90,
        nextMilestone: makeMilestone({ title: 'Final review', dueDate: '2026-12-01' }),
      }),
      makeGoal({ id: 'goal_4', title: 'Fourth goal', progressPct: 5 }),
    ];

    render(<NorthStarCard goals={goals} />);

    expect(screen.getByText('First goal')).toBeInTheDocument();
    expect(screen.getByText('Second goal')).toBeInTheDocument();
    expect(screen.getByText('Third goal')).toBeInTheDocument();
    expect(screen.queryByText('Fourth goal')).not.toBeInTheDocument();
    expect(screen.getByText('10%')).toBeInTheDocument();
    expect(screen.getByText('90%')).toBeInTheDocument();
    expect(screen.getByText(/Final review/)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /Third goal/ })).toHaveAttribute(
      'href',
      '/polestar/goal?id=goal_3',
    );
  });

  it('skips non-active goals', () => {
    render(
      <NorthStarCard
        goals={[
          makeGoal({ id: 'goal_1', title: 'Paused goal', status: 'paused' }),
          makeGoal({ id: 'goal_2', title: 'Live goal', status: 'active' }),
        ]}
      />,
    );

    expect(screen.queryByText('Paused goal')).not.toBeInTheDocument();
    expect(screen.getByText('Live goal')).toBeInTheDocument();
  });

  it('offers an empty state', () => {
    render(<NorthStarCard goals={[]} />);

    expect(screen.getByText(/No active goals yet/)).toBeInTheDocument();
  });
});
