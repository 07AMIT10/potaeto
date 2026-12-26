'use client';

import { useMemo, useState, type FormEvent } from 'react';
import { todayIso } from '@/modules/polestar/lib/format';
import type {
  Goal,
  GoalSummary,
  Milestone,
  ProgressInput,
} from '@/modules/polestar/lib/types';

export interface ProgressComposerProps {
  goal: Goal | GoalSummary;
  milestones?: Milestone[];
  onSubmit: (input: ProgressInput) => void | Promise<void>;
  onCancel?: () => void;
  busy?: boolean;
  error?: string | null;
}

/** Log one progress event in the user's own words. */
export function ProgressComposer({
  goal,
  milestones = [],
  onSubmit,
  onCancel,
  busy = false,
  error = null,
}: ProgressComposerProps) {
  const [note, setNote] = useState('');
  const [occurredOn, setOccurredOn] = useState(() => todayIso());
  const [delta, setDelta] = useState('1');
  const [metric, setMetric] = useState('');
  const [milestoneId, setMilestoneId] = useState('');
  const [validation, setValidation] = useState<string | null>(null);

  const openMilestones = useMemo(
    () => milestones.filter((milestone) => milestone.status !== 'cancelled'),
    [milestones],
  );

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const cleanNote = note.trim();
    if (!cleanNote) {
      setValidation('Write a sentence about what happened.');
      return;
    }
    const parsedDelta = delta.trim() === '' ? Number.NaN : Number(delta);
    setValidation(null);
    await onSubmit({
      note: cleanNote,
      occurredOn: occurredOn || null,
      delta: Number.isFinite(parsedDelta) ? parsedDelta : 1,
      metric: metric.trim() || null,
      milestoneId: milestoneId || null,
      source: 'manual',
    });
  }

  return (
    <form
      onSubmit={(event) => void handleSubmit(event)}
      className="card space-y-3 p-4"
      aria-label={`Log progress for ${goal.title}`}
    >
      <div className="flex items-center justify-between gap-3">
        <div className="min-w-0">
          <h3 className="text-sm font-semibold text-[var(--foreground)]">
            Log progress
          </h3>
          <p className="truncate text-xs text-[var(--muted)]">{goal.title}</p>
        </div>
        {onCancel && (
          <button
            type="button"
            className="text-xs text-[var(--muted)] hover:text-potato-600"
            onClick={onCancel}
          >
            Cancel
          </button>
        )}
      </div>

      <label className="block text-xs font-medium text-[var(--muted)]">
        What happened?
        <textarea
          className="input-field mt-1"
          value={note}
          onChange={(event) => setNote(event.target.value)}
          maxLength={4000}
          rows={3}
          required
          placeholder="Wrote the first page."
        />
      </label>

      <div className="grid gap-3 sm:grid-cols-3">
        <label className="block text-xs font-medium text-[var(--muted)]">
          Date
          <input
            type="date"
            className="input-field mt-1"
            value={occurredOn}
            onChange={(event) => setOccurredOn(event.target.value)}
          />
        </label>
        <label className="block text-xs font-medium text-[var(--muted)]">
          Amount
          <input
            type="number"
            step="any"
            className="input-field mt-1"
            value={delta}
            onChange={(event) => setDelta(event.target.value)}
          />
        </label>
        <label className="block text-xs font-medium text-[var(--muted)]">
          Unit
          <input
            className="input-field mt-1"
            value={metric}
            onChange={(event) => setMetric(event.target.value)}
            maxLength={40}
            placeholder="pages, km, minutes"
          />
        </label>
      </div>

      {openMilestones.length > 0 && (
        <label className="block text-xs font-medium text-[var(--muted)]">
          Milestone (optional)
          <select
            className="input-field mt-1"
            value={milestoneId}
            onChange={(event) => setMilestoneId(event.target.value)}
          >
            <option value="">None</option>
            {openMilestones.map((milestone) => (
              <option key={milestone.id} value={milestone.id}>
                {milestone.title}
              </option>
            ))}
          </select>
        </label>
      )}

      {(validation || error) && (
        <p role="alert" className="text-xs text-red-600">
          {validation ?? error}
        </p>
      )}

      <button type="submit" className="btn-primary w-full py-2.5" disabled={busy}>
        {busy ? 'Saving…' : 'Save progress'}
      </button>
    </form>
  );
}
