/**
 * Domain types for user-facing notes.
 *
 * The FastAPI core speaks snake_case; `NotesApi` normalizes wire rows into these
 * camelCase shapes. Keep this file free of React and fetch so tests, pages, and
 * components can share it.
 */

export type NoteSource = 'voice' | 'chat' | 'manual' | 'kindle' | 'audio' | 'import';
export type NoteStatus = 'draft' | 'confirmed' | 'archived';
export type AnchorType = 'none' | 'goal' | 'book' | 'audio' | 'day';

/** One note row from `/v1/notes`. */
export interface Note {
  id: string;
  userId: string;
  title: string;
  quote: string;
  body: string;
  source: NoteSource;
  status: NoteStatus;
  anchorType: AnchorType;
  anchorId: string | null;
  anchorLabel: string | null;
  tags: string[];
  capturedAt: string;
  confirmedAt: string | null;
  createdAt: string;
  updatedAt: string;
}

/** Non-deleted note counts by lifecycle status. */
export interface NoteCounts {
  draft: number;
  confirmed: number;
  archived: number;
}

/** One list response: a page of notes plus global counts. */
export interface NoteList {
  notes: Note[];
  counts: NoteCounts;
}

/** Body for creating a draft note. */
export interface NoteCreateInput {
  quote: string;
  title?: string;
  body?: string;
  source?: NoteSource;
  anchorType?: AnchorType;
  anchorId?: string | null;
  anchorLabel?: string | null;
  tags?: string[];
  capturedAt?: string | null;
}

/** Body for editing or confirming a note; only supplied fields change. */
export interface NotePatchInput {
  title?: string;
  quote?: string;
  body?: string;
  tags?: string[];
  anchorType?: AnchorType;
  anchorId?: string | null;
  anchorLabel?: string | null;
}

/** Filters accepted by `NotesApi.list`. */
export interface ListNotesParams {
  status?: NoteStatus | 'all';
  source?: NoteSource;
  anchorType?: AnchorType;
  anchorId?: string;
  q?: string;
  limit?: number;
  offset?: number;
}
