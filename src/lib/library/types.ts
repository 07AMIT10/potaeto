/**
 * Domain types for the audiobook library UI.
 *
 * `CoreClient` speaks snake_case to the FastAPI core; `LibraryApi` normalizes
 * the wire rows into these camelCase shapes. Keep this file free of React and
 * fetch so it can be imported by tests, pages, and components alike.
 */

/** Which long-form delivery formats the core can serve for a work's asset. */
export interface VariantAvailability {
  m4b: boolean;
  hls: boolean;
}

/** One library row from `GET /v1/library/works`. */
export interface WorkSummary {
  id: string;
  title: string;
  author: string | null;
  narrator: string | null;
  language: string | null;
  description: string | null;
  /** Import source: `librivox`, `scan`, `upload` (or a future provider). */
  source: string | null;
  totalSeconds: number;
  chapterCount: number;
  status: string;
  updatedAt: string | null;
  /** Optional artwork URL supplied by a future core; never a local path. */
  coverUrl: string | null;
  /** Recording-level media asset, when the list/detail endpoint exposes it. */
  assetId: string | null;
  /** Media variants currently available for `assetId`. */
  variants: VariantAvailability;
}

/** One chapter row. Times are seconds from the start of the recording. */
export interface Chapter {
  id: string;
  chapterNo: number;
  title: string;
  startSeconds: number;
  endSeconds: number;
  durationSeconds: number;
  /**
   * Playable asset for this chapter, when the core stores one file per
   * chapter. Null for single-file recordings, which use the work asset.
   */
  assetId?: string | null;
}

/** A recording (an edition) belonging to a work. */
export interface RecordingSummary {
  id: string;
  workId: string;
  source: string | null;
  title: string;
  narrator: string | null;
  language: string | null;
  totalSeconds: number;
  chapterCount: number;
  status: string;
}

/** Listening progress for one asset, keyed per user by the core. */
export interface WorkProgress {
  workId: string;
  chapterId: string | null;
  assetId: string | null;
  /** Position inside the current asset/file. */
  positionSeconds: number;
  /** Offset of that asset's chapter inside a chapter-per-file book. */
  chapterStartSeconds?: number;
  durationSeconds: number;
  finished: boolean;
  updatedAt: string | null;
}

/** Full work detail: work fields flattened plus chapters/progress/recordings. */
export interface WorkDetail extends WorkSummary {
  chapters: Chapter[];
  progress: WorkProgress | null;
  recordings: RecordingSummary[];
}

/** A bookmark pinned to a work/position. */
export interface Bookmark {
  id: string;
  workId: string;
  chapterId: string | null;
  assetId: string | null;
  positionSeconds: number;
  label: string | null;
  note: string | null;
  createdAt: string | null;
}

export type MediaVariant = 'm4b' | 'hls';

/** Short-lived media ticket from `POST /v1/library/assets/{id}/ticket`. */
export interface MediaTicket {
  assetId: string;
  token: string;
  /** Same-origin URL (relative) for the M4B or the HLS playlist. */
  url: string;
  expiresAt: number;
  mimeType: string;
  bytes: number;
  durationSeconds: number;
}

export type ImportKind = 'librivox' | 'scan' | 'upload' | string;
export type ImportStatus =
  | 'queued'
  | 'running'
  | 'completed'
  | 'failed'
  | 'cancelled'
  | string;

/** One import queue row from `GET /v1/library/imports`. */
export interface ImportJob {
  id: string;
  kind: ImportKind;
  status: ImportStatus;
  stage: string | null;
  /** 0..1 where the core reports it; null when unknown. */
  progress: number | null;
  remoteId: string | null;
  workId: string | null;
  error: string | null;
  attempts: number;
  counts: Record<string, number>;
  createdAt: string | null;
  updatedAt: string | null;
}

/** One result from the LibriVox search proxy. */
export interface LibriVoxResult {
  remoteId: string;
  title: string;
  author: string | null;
  narrator: string | null;
  language: string | null;
  chapterCount: number;
  durationSeconds: number;
  catalogUrl: string | null;
  iaIdentifier: string | null;
}

/** Core capabilities and storage summary from `GET /v1/library/status`. */
export interface LibraryStatus {
  enabled: boolean;
  capabilities: {
    ffprobe: boolean;
    ffmpeg: boolean;
    mutagen: boolean;
    canProbe: boolean;
    canTranscode: boolean;
  };
  freeBytes: number;
  workCount: number;
  imports: Record<string, number>;
}

/** Input for `putProgress`. */
export interface ProgressInput {
  positionSeconds: number;
  durationSeconds: number;
  chapterId?: string | null;
  finished?: boolean | null;
}

/** Input for `uploadBook`. */
export interface UploadInput {
  file: File;
  title?: string;
  author?: string;
}
