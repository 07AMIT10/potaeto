'use client';

import { useState } from 'react';
import Link from 'next/link';
import type { WearablesOverview } from '@/modules/wearables/lib/types';
import {
  formatShortTimestamp,
  groupVoiceNoteChains,
  transcriptStatusPillClass,
  type VoiceNoteChain,
} from './helpers';

export interface VoiceNotesTabProps {
  overview: WearablesOverview | null;
  loading: boolean;
  error: string | null;
  playingClipId: string | null;
  playingClipUrl: string | null;
  onPlayClip: (clipId: string) => void | Promise<void>;
  audioStatus: string | null;
}

const TRANSCRIPT_CLAMP_THRESHOLD = 260;

function formatDuration(durationMs: number): string {
  return `${(durationMs / 1000).toFixed(1)}s`;
}

function formatSize(byteSize: number): string {
  return `${Math.round(byteSize / 1024)} KB`;
}

function VoiceNoteChainCard({
  chain,
  playingClipId,
  playingClipUrl,
  onPlayClip,
}: {
  chain: VoiceNoteChain;
  playingClipId: string | null;
  playingClipUrl: string | null;
  onPlayClip: (clipId: string) => void | Promise<void>;
}) {
  const [expanded, setExpanded] = useState(false);
  const singleClip = chain.parts.length === 1 ? chain.parts[0] : null;
  const isLongTranscript = chain.transcriptText.length > TRANSCRIPT_CLAMP_THRESHOLD;
  const isActiveChain =
    playingClipId != null && chain.parts.some((clip) => clip.id === playingClipId);

  return (
    <article
      data-testid={`voice-chain-${chain.key}`}
      className="space-y-2 rounded-lg border border-[var(--card-border)] bg-[var(--card)] p-3"
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          <span className="text-xs font-semibold text-[var(--foreground)]">
            {formatShortTimestamp(chain.latestMs)}
          </span>
          <span className="text-xs text-[var(--muted)]">{formatDuration(chain.totalDurationMs)}</span>
          {chain.parts.length > 1 && (
            <span className="rounded-full border border-[var(--card-border)] px-2 py-0.5 text-[11px] font-medium text-[var(--muted)]">
              {chain.parts.length} parts
            </span>
          )}
          {chain.status && (
            <span
              className={`rounded-full border px-2 py-0.5 text-[11px] font-medium ${transcriptStatusPillClass(chain.status)}`}
            >
              {chain.status}
            </span>
          )}
        </div>
        {chain.noteId && (
          <Link
            href="/notes"
            className="px-1.5 py-0.5 text-[11px] font-medium text-potato-600 hover:underline dark:text-potato-400"
          >
            Open Note ›
          </Link>
        )}
      </div>

      {chain.transcriptText && (
        <div className="space-y-1">
          <p
            className={`whitespace-pre-wrap border-l-2 border-potato-500/50 pl-3 text-sm text-[var(--foreground)] ${
              isLongTranscript && !expanded ? 'line-clamp-4' : ''
            }`}
          >
            {chain.transcriptText}
          </p>
          {isLongTranscript && (
            <button
              type="button"
              onClick={() => setExpanded((value) => !value)}
              className="ml-3 text-[11px] font-medium text-potato-600 hover:underline dark:text-potato-400"
            >
              {expanded ? 'Show less' : 'Show more'}
            </button>
          )}
        </div>
      )}
      {chain.transcriptError && (
        <p className="text-[11px] text-red-500">{chain.transcriptError}</p>
      )}

      <div className="space-y-1 border-t border-[var(--card-border)] pt-2">
        {singleClip ? (
          <div
            key={singleClip.id}
            title={singleClip.id}
            className="flex flex-wrap items-center justify-between gap-2 py-0.5"
          >
            <span className="text-xs text-[var(--muted)]">
              {`${formatDuration(singleClip.duration_ms)} · ${formatSize(singleClip.byte_size)}`}
            </span>
            <button
              type="button"
              onClick={() => void onPlayClip(singleClip.id)}
              className="btn-secondary px-2.5 py-1 text-xs"
            >
              Play WAV
            </button>
          </div>
        ) : (
          chain.parts.map((clip, idx) => (
            <div
              key={clip.id}
              title={clip.id}
              className="flex flex-wrap items-center justify-between gap-2 py-0.5"
            >
              <span className="text-xs font-medium text-[var(--foreground)]">
                {`Part ${(clip.part_index ?? idx) + 1} · ${formatDuration(clip.duration_ms)} · ${formatSize(clip.byte_size)}`}
              </span>
              <button
                type="button"
                onClick={() => void onPlayClip(clip.id)}
                className="btn-secondary px-2.5 py-1 text-xs"
              >
                Play WAV
              </button>
            </div>
          ))
        )}
      </div>

      {isActiveChain && playingClipUrl && (
        <audio controls autoPlay src={playingClipUrl} className="w-full h-10 mt-2" />
      )}
    </article>
  );
}

export function VoiceNotesTab({
  overview,
  loading,
  error,
  playingClipId,
  playingClipUrl,
  onPlayClip,
  audioStatus,
}: VoiceNotesTabProps) {
  const chains = overview?.audio_clips.length
    ? groupVoiceNoteChains(overview.audio_clips)
    : [];

  return (
    <section className="space-y-2" aria-label="Watch voice notes">
      <h2 className="text-sm font-semibold text-[var(--foreground)]">Watch Voice Notes</h2>
      {audioStatus && (
        <p role="alert" className="text-xs text-red-500">
          {audioStatus}
        </p>
      )}
      {loading && !overview ? (
        <p role="status" className="text-xs text-[var(--muted)]">
          Loading voice notes…
        </p>
      ) : error && !overview ? (
        <p className="text-xs text-[var(--muted)]">
          Couldn&apos;t load voice notes. Use Retry above to try again.
        </p>
      ) : chains.length ? (
        <div className="space-y-2 text-xs">
          {chains.map((chain) => (
            <VoiceNoteChainCard
              key={chain.key}
              chain={chain}
              playingClipId={playingClipId}
              playingClipUrl={playingClipUrl}
              onPlayClip={onPlayClip}
            />
          ))}
        </div>
      ) : (
        <p className="text-xs text-[var(--muted)]">No opt-in watch voice clips uploaded yet.</p>
      )}
    </section>
  );
}
