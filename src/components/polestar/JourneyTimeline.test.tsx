import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { JourneyTimeline } from './JourneyTimeline';
import { makeEvent, makeGoal } from './fixtures';

afterEach(cleanup);

function isBefore(first: HTMLElement, second: HTMLElement): boolean {
  return Boolean(
    first.compareDocumentPosition(second) & Node.DOCUMENT_POSITION_FOLLOWING,
  );
}

describe('JourneyTimeline', () => {
  it('shows events newest first with goal, note, date, and metric', () => {
    const goals = [
      makeGoal({ id: 'goal_1', title: 'Ship the example project' }),
      makeGoal({ id: 'goal_2', title: 'Second goal' }),
    ];
    const events = [
      makeEvent({
        id: 'pev_1',
        goalId: 'goal_1',
        occurredOn: '2026-11-20',
        note: 'Wrote two pages.',
        delta: 2,
        metric: 'pages',
        source: 'voice',
      }),
      makeEvent({
        id: 'pev_2',
        goalId: 'goal_2',
        occurredOn: '2026-11-21',
        note: 'Reviewed the draft.',
        delta: 1,
        metric: null,
        source: 'manual',
      }),
    ];

    render(<JourneyTimeline events={events} goals={goals} />);

    const newer = screen.getByText('Reviewed the draft.');
    const older = screen.getByText('Wrote two pages.');
    expect(isBefore(newer, older)).toBe(true);
    expect(screen.getByText('Second goal')).toBeInTheDocument();
    expect(screen.getByText('Ship the example project')).toBeInTheDocument();
    expect(screen.getByText('November 21, 2026')).toBeInTheDocument();
    expect(screen.getByText('November 20, 2026')).toBeInTheDocument();
    expect(screen.getByText('2 pages')).toBeInTheDocument();
    expect(screen.getByText('Voice')).toBeInTheDocument();
    expect(screen.getByText('Manual')).toBeInTheDocument();
  });

  it('falls back to a generic goal label for an unknown goal id', () => {
    render(
      <JourneyTimeline
        events={[makeEvent({ goalId: 'goal_deleted', note: 'An orphaned entry.' })]}
        goals={[]}
      />,
    );

    expect(screen.getByText('Goal')).toBeInTheDocument();
    expect(screen.getByText('An orphaned entry.')).toBeInTheDocument();
  });

  it('offers an empty state', () => {
    render(<JourneyTimeline events={[]} goals={[]} />);

    expect(screen.getByText(/No progress logged yet/)).toBeInTheDocument();
  });
});
