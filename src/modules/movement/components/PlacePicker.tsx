'use client';

import { useState, type FormEvent, type Ref } from 'react';
import type { MovementPlace, MovementPlaceKind } from '@/modules/movement/lib/types';

export interface PlacePickerStart {
  lat: number;
  lon: number;
}

/** The create-form fields the page turns into a `MovementPlaceInput`. */
export interface PlacePickerCreateInput {
  name: string;
  radiusM: number;
  kind: MovementPlaceKind;
}

const DEFAULT_RADIUS_M = 150;
const DEFAULT_KIND: MovementPlaceKind = 'place';

const KIND_OPTIONS: Array<{ value: MovementPlaceKind; label: string }> = [
  { value: 'place', label: 'Place' },
  { value: 'home', label: 'Home' },
  { value: 'park', label: 'Park' },
  { value: 'trail', label: 'Trail' },
  { value: 'other', label: 'Other' },
];

export interface PlacePickerProps {
  places: MovementPlace[];
  value: string | null;
  /** The session's recorded start fix; a place is centred here, never geocoded. */
  start: PlacePickerStart | null;
  /**
   * A point clicked on the map; when set, the create form centres the new
   * place there instead of on the session start.
   */
  centreOverride?: PlacePickerStart | null;
  busy?: boolean;
  onSelect: (placeId: string) => void;
  /**
   * Rejecting keeps the entered name/radius/kind for a retry; resolving
   * clears the form. The page owns any error message.
   */
  onCreate: (input: PlacePickerCreateInput) => void | Promise<void>;
  /** Anchor for the "Name this place" call to action on the detail page. */
  id?: string;
  pickerRef?: Ref<HTMLDivElement>;
  /** The create-from-start name field, focused by the call to action. */
  nameInputRef?: Ref<HTMLInputElement>;
}

/**
 * The owner's own small place list. New names are centred on the recorded
 * start of this session, or on a point clicked on the map when one is given;
 * no address lookup or external service is involved.
 */
export function PlacePicker({
  places,
  value,
  start,
  centreOverride,
  busy = false,
  onSelect,
  onCreate,
  id,
  pickerRef,
  nameInputRef,
}: PlacePickerProps) {
  const [name, setName] = useState('');
  const [radius, setRadius] = useState(String(DEFAULT_RADIUS_M));
  const [kind, setKind] = useState<MovementPlaceKind>(DEFAULT_KIND);
  const [creating, setCreating] = useState(false);

  const centre = centreOverride ?? start;

  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const trimmed = name.trim();
    if (!trimmed || !centre || creating) return;
    const parsedRadius = Number(radius);
    const radiusM =
      Number.isFinite(parsedRadius) && parsedRadius > 0 ? parsedRadius : DEFAULT_RADIUS_M;
    setCreating(true);
    try {
      await onCreate({ name: trimmed, radiusM, kind });
      setName('');
      setRadius(String(DEFAULT_RADIUS_M));
      setKind(DEFAULT_KIND);
    } catch {
      // The page already surfaced the failure; keep the entered values so a
      // retry does not have to retype them (or lose the clicked centre).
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
            disabled={!centre || !name.trim() || busy || creating}
          >
            {centreOverride ? 'Create place from map point' : 'Create place from start'}
          </button>
        </div>
        <div className="flex flex-wrap gap-2">
          <div className="min-w-32 flex-1">
            <label
              htmlFor="new-place-radius"
              className="block text-[10px] font-semibold uppercase tracking-wide text-[var(--muted)]"
            >
              Radius (m)
            </label>
            <input
              id="new-place-radius"
              type="number"
              min={1}
              inputMode="numeric"
              value={radius}
              disabled={busy || creating}
              onChange={(event) => setRadius(event.target.value)}
              className="input-field mt-1 min-h-11 w-full"
            />
          </div>
          <div className="min-w-32 flex-1">
            <label
              htmlFor="new-place-kind"
              className="block text-[10px] font-semibold uppercase tracking-wide text-[var(--muted)]"
            >
              Kind
            </label>
            <select
              id="new-place-kind"
              value={kind}
              disabled={busy || creating}
              onChange={(event) => setKind(event.target.value as MovementPlaceKind)}
              className="input-field mt-1 min-h-11 w-full"
            >
              {KIND_OPTIONS.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </div>
        </div>
        {centreOverride ? (
          <p className="text-[11px] text-[var(--muted)]">
            This place will be centred on the point you clicked on the map.
          </p>
        ) : !centre ? (
          <p className="text-[11px] text-[var(--muted)]">
            This session has no recorded start point to name a place from.
          </p>
        ) : null}
      </form>
    </div>
  );
}
