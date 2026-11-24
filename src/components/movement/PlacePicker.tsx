'use client';

import { useState, type FormEvent, type Ref } from 'react';
import type { MovementPlace } from '@/lib/movement/types';

export interface PlacePickerStart {
  lat: number;
  lon: number;
}

export interface PlacePickerProps {
  places: MovementPlace[];
  value: string | null;
  /** The session's recorded start fix; a place is centred here, never geocoded. */
  start: PlacePickerStart | null;
  busy?: boolean;
  onSelect: (placeId: string) => void;
  onCreate: (name: string) => void | Promise<void>;
  /** Anchor for the "Name this place" call to action on the detail page. */
  id?: string;
  pickerRef?: Ref<HTMLDivElement>;
  /** The create-from-start name field, focused by the call to action. */
  nameInputRef?: Ref<HTMLInputElement>;
}

/**
 * The owner's own small place list. New names are centred on the recorded
 * start of this session; no address lookup or external service is involved.
 */
export function PlacePicker({
  places,
  value,
  start,
  busy = false,
  onSelect,
  onCreate,
  id,
  pickerRef,
  nameInputRef,
}: PlacePickerProps) {
  const [name, setName] = useState('');
  const [creating, setCreating] = useState(false);

  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const trimmed = name.trim();
    if (!trimmed || !start || creating) return;
    setCreating(true);
    try {
      await onCreate(trimmed);
      setName('');
    } finally {
      setCreating(false);
    }
  }

  return (
    <div id={id} ref={pickerRef} className="mt-3 space-y-4">
      <div>
        <label
          htmlFor="session-place"
          className="block text-[10px] font-semibold uppercase tracking-wide text-[var(--muted)]"
        >
          Place
        </label>
        <select
          id="session-place"
          value={value ?? ''}
          disabled={busy}
          onChange={(event) => onSelect(event.target.value)}
          className="input-field mt-1 min-h-11"
        >
          <option value="">No place</option>
          {places.map((place) => (
            <option key={place.id} value={place.id}>
              {place.name}
            </option>
          ))}
        </select>
      </div>

      <form onSubmit={(event) => void create(event)} className="space-y-2">
        <label
          htmlFor="new-place-name"
          className="block text-[10px] font-semibold uppercase tracking-wide text-[var(--muted)]"
        >
          New place name
        </label>
        <div className="flex flex-wrap gap-2">
          <input
            id="new-place-name"
            ref={nameInputRef}
            value={name}
            maxLength={80}
            disabled={busy || creating}
            onChange={(event) => setName(event.target.value)}
            placeholder="e.g. Lake loop"
            className="input-field min-h-11 min-w-0 flex-1"
          />
          <button
            type="submit"
            className="btn-secondary min-h-11 px-4 py-2 text-xs"
            disabled={!start || !name.trim() || busy || creating}
          >
            Create place from start
          </button>
        </div>
        {!start && (
          <p className="text-[11px] text-[var(--muted)]">
            This session has no recorded start point to name a place from.
          </p>
        )}
      </form>
    </div>
  );
}
