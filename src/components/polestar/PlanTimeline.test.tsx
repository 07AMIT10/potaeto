import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { PlanTimeline } from './PlanTimeline';
import { makeGoal, makeMilestone } from './fixtures';

afterEach(cleanup);

function isBefore(first: HTMLElement, second: HTMLElement): boolean {
  return Boolean(
    first.compareDocumentPosition(second) & Node.DOCUMENT_POSITION_FOLLOWING,
  );
}

describe('PlanTimeline', () => {
  it('orders goals and milestones by date around a today marker', () => {
    const goals = [
      makeGoal({
        id: 'goal_late',
        title: 'Later goal',
        targetDate: '2026-12-10',
        nextMilestone: null,
      }),
      makeGoal({
        id: 'goal_soon',
        title: 'Sooner goal',
        targetDate: '2026-11-20',
        status: 'achieved',
      }),
    ];
    const milestones = [
      makeMilestone({
        id: 'ms_1',
        goalId: 'goal_other',
        title: 'Draft the plan',
        dueDate: '2026-11-25',
      }),
      makeMilestone({
        id: 'ms_2',
        goalId: 'goal_other',
        title: 'Undated step',
        dueDate: null,
      }),
    ];

    render(
      <PlanTimeline goals={goals} milestones={milestones} today="2026-11-23" />,
    );

    expect(screen.getByLabelText('Today marker')).toBeInTheDocument();
    expect(screen.getByText('November 2026')).toBeInTheDocument();
    expect(screen.getByText('December 2026')).toBeInTheDocument();
    expect(screen.getByText('No date')).toBeInTheDocument();

    const sooner = screen.getByText('Sooner goal');
    const marker = screen.getByLabelText('Today marker');
    const milestone = screen.getByText('Draft the plan');
    const later = screen.getByText('Later goal');
    const undated = screen.getByText('Undated step');

    expect(isBefore(sooner, marker)).toBe(true);
    expect(isBefore(marker, milestone)).toBe(true);
    expect(isBefore(milestone, later)).toBe(true);
    expect(isBefore(later, undated)).toBe(true);
  });

  it('shows the today marker when everything is in the past', () => {
    render(
      <PlanTimeline
        goals={[makeGoal({ title: 'Old goal', targetDate: '2026-01-01' })]}
        milestones={[]}
        today="2026-11-23"
      />,
    );

    const goal = screen.getByText('Old goal');
    const marker = screen.getByLabelText('Today marker');
    expect(isBefore(goal, marker)).toBe(true);
  });

  it('offers an empty state', () => {
    render(<PlanTimeline goals={[]} milestones={[]} today="2026-11-23" />);

    expect(screen.getByText(/No goals or milestones yet/)).toBeInTheDocument();
    expect(screen.getByLabelText('Today marker')).toBeInTheDocument();
  });
});
