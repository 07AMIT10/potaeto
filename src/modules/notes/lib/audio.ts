/**
 * Pure helpers for parsing and fetching authenticated watch voice-note audio
 * attachments referenced inside note bodies.
 */

export const NOTE_AUDIO_CLIP_ID_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/;
export const NOTE_WEARABLE_SESSION_ID_RE = /^ws_[A-Za-z0-9][A-Za-z0-9_-]{0,123}$/;

const AUDIO_PATH_RE = /\/v1\/wearables\/audio\/([^\s?#"'`<>]+?)\.wav(?=$|[\s),;"'`<>])/g;
const SESSION_LINE_RE = /^\s*(?:[-*•]\s*)?session:\s*`?([^`\s]+)`?\s*$/i;
const SESSION_TOKEN_RE = /(?:^|[\s`(])(ws_[A-Za-z0-9_-]+)(?=$|[\s`),.;\]"'])/;
const SUMMARY_LINE_RE = /^\s*watch voice note\s*\([^)]*\)\s*$/i;

export interface NoteAudioSegment {
  clipId: string;
  label: string;
  durationLabel: string | null;
  sampleRateLabel: string | null;
  path: string;
}

export function isValidNoteAudioClipId(clipId: string): boolean {
  return NOTE_AUDIO_CLIP_ID_RE.test(clipId);
}

function formatSampleRate(rawRate: string): string | null {
  const match = rawRate.trim().match(/^(\d+(?:\.\d+)?)\s*(k?hz)$/i);
  if (!match) return null;
  const numeric = Number(match[1]);
  if (!Number.isFinite(numeric) || numeric <= 0) return null;
  const unit = match[2].toLowerCase();
  if (unit === 'khz') {
    const rounded = Number.isInteger(numeric) ? String(numeric) : String(Number(numeric.toFixed(2)));
    return `${rounded} kHz`;
  }
  if (numeric >= 1000) {
    const khz = numeric / 1000;
    const rounded = Number.isInteger(khz) ? String(khz) : String(Number(khz.toFixed(2)));
    return `${rounded} kHz`;
  }
  return `${Math.round(numeric)} Hz`;
}

function parseSegmentMetadata(suffix: string): {
  durationLabel: string | null;
  sampleRateLabel: string | null;
} {
  const parenMatch = suffix.match(/^\s*\(([^)]+)\)/);
  if (!parenMatch) {
    return { durationLabel: null, sampleRateLabel: null };
  }
  let durationLabel: string | null = null;
  let sampleRateLabel: string | null = null;
  const parts = parenMatch[1].split(',').map((part) => part.trim()).filter(Boolean);
  for (const part of parts) {
    if (!durationLabel && /^\d+(?:\.\d+)?\s*(?:s|sec|ms|m|min)$/i.test(part)) {
      durationLabel = part.replace(/\s+/g, '');
      continue;
    }
    if (!sampleRateLabel) {
      const formattedRate = formatSampleRate(part);
      if (formattedRate) {
        sampleRateLabel = formattedRate;
      }
    }
  }
  return { durationLabel, sampleRateLabel };
}

function extractSegmentLabel(prefix: string, fallbackIndex: number): string {
  const cleaned = prefix
    .replace(/^\s*[-*•]\s*/, '')
    .replace(/:\s*$/, '')
    .trim();
  if (!cleaned || cleaned.includes('://')) {
    return `Part ${fallbackIndex}`;
  }
  return cleaned;
}

function extractValidSegmentsFromLine(
  line: string,
  seen: Set<string>,
  startIndex: number,
): NoteAudioSegment[] {
  const found: NoteAudioSegment[] = [];
  AUDIO_PATH_RE.lastIndex = 0;
  let match: RegExpExecArray | null;
  while ((match = AUDIO_PATH_RE.exec(line)) !== null) {
    const clipId = match[1];
    if (!isValidNoteAudioClipId(clipId) || seen.has(clipId)) {
      continue;
    }
    seen.add(clipId);
    const prefix = line.slice(0, match.index);
    const suffix = line.slice(match.index + match[0].length);
    const { durationLabel, sampleRateLabel } = parseSegmentMetadata(suffix);
    found.push({
      clipId,
      label: extractSegmentLabel(prefix, startIndex + found.length + 1),
      durationLabel,
      sampleRateLabel,
      path: `/v1/wearables/audio/${clipId}.wav`,
    });
  }
  return found;
}

/**
 * Extract validated, deduplicated watch voice-note WAV segments from a note body
 * while preserving their original order.
 */
export function parseNoteAudioSegments(body: string): NoteAudioSegment[] {
  if (!body) return [];
  const segments: NoteAudioSegment[] = [];
  const seen = new Set<string>();
  for (const line of body.split(/\r?\n/)) {
    const lineSegments = extractValidSegmentsFromLine(line, seen, segments.length);
    segments.push(...lineSegments);
  }
  return segments;
}

/**
 * Extract a validated `ws_...` wearable session ID from a note body, if present.
 */
export function parseNoteWearableSessionId(body: string): string | null {
  if (!body) return null;
  for (const line of body.split(/\r?\n/)) {
    const lineMatch = line.match(SESSION_LINE_RE);
    if (lineMatch) {
      const candidate = lineMatch[1];
      return NOTE_WEARABLE_SESSION_ID_RE.test(candidate) ? candidate : null;
    }
  }
  const tokenMatch = body.match(SESSION_TOKEN_RE);
  if (tokenMatch && NOTE_WEARABLE_SESSION_ID_RE.test(tokenMatch[1])) {
    return tokenMatch[1];
  }
  return null;
}

/**
 * Remove machine-generated watch voice-note metadata lines that were parsed
 * cleanly, leaving any custom user notes or unparsed text intact.
 */
export function stripNoteAudioMetadata(body: string): string {
  if (!body) return '';
  const segments = parseNoteAudioSegments(body);
  const sessionId = parseNoteWearableSessionId(body);
  if (segments.length === 0 && !sessionId) {
    return body;
  }

  const validClipIds = new Set(segments.map((segment) => segment.clipId));
  const keptLines: string[] = [];

  for (const line of body.split(/\r?\n/)) {
    AUDIO_PATH_RE.lastIndex = 0;
    let hasAudioPath = false;
    let allParsedCleanly = true;
    let match: RegExpExecArray | null;
    while ((match = AUDIO_PATH_RE.exec(line)) !== null) {
      hasAudioPath = true;
      if (!validClipIds.has(match[1])) {
        allParsedCleanly = false;
        break;
      }
    }
    if (hasAudioPath && allParsedCleanly) continue;

    const sessionLineMatch = line.match(SESSION_LINE_RE);
    if (sessionLineMatch && NOTE_WEARABLE_SESSION_ID_RE.test(sessionLineMatch[1])) {
      continue;
    }

    if (SUMMARY_LINE_RE.test(line)) {
      continue;
    }

    keptLines.push(line);
  }

  return keptLines.join('\n').replace(/\n{3,}/g, '\n\n').trim();
}

/** Read the paired device bearer token from localStorage when running in a browser. */
export function getNoteAudioAuthHeaders(): Record<string, string> {
  const headers: Record<string, string> = {};
  if (typeof window !== 'undefined') {
    try {
      const token = localStorage.getItem('potaeto_device_token');
      if (token) headers['Authorization'] = `Bearer ${token}`;
    } catch {
      // Storage access restricted
    }
  }
  return headers;
}

/**
 * Fetch an authenticated WAV clip blob from `/v1/wearables/audio/{clipId}.wav`.
 */
export async function fetchNoteAudioBlob(
  baseUrl: string,
  headers: Record<string, string>,
  clipId: string,
): Promise<Blob> {
  if (!isValidNoteAudioClipId(clipId)) {
    throw new Error('Invalid audio clip ID');
  }
  const normalizedBase = baseUrl.replace(/\/+$/, '');
  const res = await fetch(
    `${normalizedBase}/v1/wearables/audio/${encodeURIComponent(clipId)}.wav`,
    {
      credentials: 'include',
      headers,
    },
  );
  if (!res.ok) {
    throw new Error(`Audio fetch failed (${res.status})`);
  }
  return await res.blob();
}
