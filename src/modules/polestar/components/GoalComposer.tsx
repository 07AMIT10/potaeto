'use client';

import { useState, type FormEvent } from 'react';
import type { GoalHorizon, GoalInput, GoalSummary } from '@/modules/polestar/lib/types';

const HORIZON_OPTIONS: Array<{ value: GoalHorizon; label: string }> = [
  { value: 'quarter', label: 'This quarter' },
  { value: '1y', label: '1 year' },
  { value: '3y', label: '3 years' },
  { value: '5y', label: '5 years' },
  { value: '10y', label: '10 years' },
  { value: 'life', label: 'Life' },
  { value: 'custom', label: 'Custom' },
];

export interface GoalComposerProps {
  onSubmit: (input: GoalInput) => void | Promise<void>;
  onCancel?: () => void;
  /** Existing goals offered as an optional parent. */
  parents?: GoalSummary[];
  busy?: boolean;
  error?: string | null;
}

/** Create a goal. Only the title is required; the rest is context. */
export function GoalComposer({
  onSubmit,
  onCancel,
  parents = [],
  busy = false,
  error = null,
}: GoalComposerProps) {
  const [title, setTitle] = useState('');
  const [why, setWhy] = useState('');
  const [horizon, setHorizon] = useState<GoalHorizon>('1y');
  const [targetDate, setTargetDate] = useState('');
  const [parentId, setParentId] = useState('');
  const [validation, setValidation] = useState<string | null>(null);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const cleanTitle = title.trim();
    if (!cleanTitle) {
      setValidation('Give the goal a title.');
      return;
    }
    setValidation(null);
    const input: GoalInput = {
      title: cleanTitle,
      why: why.trim(),
      horizon,
      targetDate: targetDate || null,
      parentId: parentId || null,
    };
    await onSubmit(input);
  }

  return (
    <form
      onSubmit={(event) => void handleSubmit(event)}
      className="card space-y-3 p-4"
      aria-label="New goal"
    >
      <div className="flex items-center justify-between gap-3">
        <h3 className="text-sm font-semibold text-[var(--foreground)]">New goal</h3>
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
        Title
        <input
          className="input-field mt-1"
          value={title}
          onChange={(event) => setTitle(event.target.value)}
          maxLength={300}
          required
          placeholder="What are you aiming at?"
        />
      </label>

      <label className="block text-xs font-medium text-[var(--muted)]">
        Why
        <textarea
          className="input-field mt-1"
          value={why}
          onChange={(event) => setWhy(event.target.value)}
          maxLength={4000}
          rows={3}
          placeholder="Why does this matter?"
        />
      </label>

      <div className="grid gap-3 sm:grid-cols-2">
        <label className="block text-xs font-medium text-[var(--muted)]">
          Horizon
          <select
            className="input-field mt-1"
            value={horizon}
            onChange={(event) => setHorizon(event.target.value as GoalHorizon)}
          >
            {HORIZON_OPTIONS.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </select>
        </label>

        <label className="block text-xs font-medium text-[var(--muted)]">
          Target date
          <input
            type="date"
            className="input-field mt-1"
            value={targetDate}
            onChange={(event) => setTargetDate(event.target.value)}
          />
        </label>
      </div>

      {parents.length > 0 && (
        <label className="block text-xs font-medium text-[var(--muted)]">
          Parent goal (optional)
          <select
            className="input-field mt-1"
            value={parentId}
            onChange={(event) => setParentId(event.target.value)}
          >
            <option value="">No parent</option>
            {parents.map((parent) => (
              <option key={parent.id} value={parent.id}>
                {parent.title}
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
        {busy ? 'Creating…' : 'Create goal'}
      </button>
    </form>
  );
}
