/**
 * Small, dependency-free formatters shared by the Polestar views.
 *
 * Dates cross the wire as `YYYY-MM-DD` and are displayed with a fixed English
 * month table so tests and server-rendered markup never depend on the host
 * locale. "Today" is the UTC date, matching the core's ledger dates.
 */

import type { GoalHorizon, GoalStatus, MilestoneStatus, ProgressSource } from './types';

const MONTHS = [
  'January',
  'February',
  'March',
  'April',
  'May',
  'June',
  'July',
  'August',
  'September',
  'October',
  'November',
  'December',
];

export function todayIso(now: Date = new Date()): string {
  return now.toISOString().slice(0, 10);
}

export function formatDate(value: string | null | undefined): string {
  if (!value) return 'No date';
  const [year, month, day] = value.slice(0, 10).split('-').map(Number);
  if (!year || !month || !day || month < 1 || month > 12) return value;
  return `${MONTHS[month - 1]} ${day}, ${year}`;
}

export function formatMonth(monthKey: string): string {
  const [year, month] = monthKey.split('-').map(Number);
  if (!year || !month || month < 1 || month > 12) return monthKey;
  return `${MONTHS[month - 1]} ${year}`;
}

export function formatDaysRemaining(days: number | null | undefined): string {
  if (days === null || days === undefined) return '';
  if (days === 0) return 'Due today';
  if (days > 0) return days === 1 ? '1 day left' : `${days} days left`;
  const overdue = Math.abs(days);
  return overdue === 1 ? '1 day overdue' : `${overdue} days overdue`;
}

export function formatProgress(pct: number): string {
  const safe = Number.isFinite(pct) ? Math.min(100, Math.max(0, pct)) : 0;
  return `${Math.round(safe)}%`;
}

export function progressFraction(pct: number): number {
  const safe = Number.isFinite(pct) ? Math.min(100, Math.max(0, pct)) : 0;
  return safe / 100;
}

export function horizonLabel(horizon: GoalHorizon): string {
  switch (horizon) {
    case 'life':
      return 'Life';
    case '10y':
      return '10 years';
    case '5y':
      return '5 years';
    case '3y':
      return '3 years';
    case '1y':
      return '1 year';
    case 'quarter':
      return 'Quarter';
    case 'custom':
      return 'Custom';
    default:
      return horizon;
  }
}

export function statusLabel(status: GoalStatus): string {
  switch (status) {
    case 'active':
      return 'Active';
    case 'paused':
      return 'Paused';
    case 'achieved':
      return 'Achieved';
    case 'abandoned':
      return 'Abandoned';
    default:
      return status;
  }
}

export function milestoneStatusLabel(status: MilestoneStatus): string {
  switch (status) {
    case 'pending':
      return 'Pending';
    case 'done':
      return 'Done';
    case 'missed':
      return 'Missed';
    case 'cancelled':
      return 'Cancelled';
    default:
      return status;
  }
}

export function sourceLabel(source: ProgressSource): string {
  switch (source) {
    case 'voice':
      return 'Voice';
    case 'chat':
      return 'Chat';
    case 'manual':
      return 'Manual';
    case 'derived':
      return 'Derived';
    default:
      return source;
  }
}

export function formatDelta(delta: number, metric: string | null): string {
  if (!Number.isFinite(delta)) return metric ?? '';
  return metric ? `${delta} ${metric}` : String(delta);
}
