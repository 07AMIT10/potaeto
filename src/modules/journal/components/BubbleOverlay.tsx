'use client';

import { useEffect, useRef } from 'react';

/** One live-helper bubble as the overlay renders it (spec §7.3). */
export interface OverlayBubble {
  category: string;
  text: string;
  engaged?: boolean;
  pinned?: boolean;
  shownAt?: number | string;
}

export interface BubbleOverlayProps {
  bubbles: OverlayBubble[];
  onDismiss: (bubble: OverlayBubble) => void;
  onPin: (bubble: OverlayBubble) => void;
  onMuteCategory: (category: string) => void;
}

const LONG_PRESS_MS = 600;

/**
 * Bottom-corner bubble stack. Rendering never steals focus and nothing
 * here ever speaks aloud: bubbles are text-only, dismiss with ✕ (counts
 * as ignored), pin to keep (counts as engaged for saving), and mute a
 * category with the button or a long-press.
 */
export function BubbleOverlay({
  bubbles,
  onDismiss,
  onPin,
  onMuteCategory,
}: BubbleOverlayProps) {
  const pressTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    return () => {
      if (pressTimer.current) clearTimeout(pressTimer.current);
    };
  }, []);

  if (bubbles.length === 0) return null;

  const cancelPress = () => {
    if (pressTimer.current) {
      clearTimeout(pressTimer.current);
      pressTimer.current = null;
    }
  };

  return (
    <div
      className="pointer-events-none fixed bottom-4 right-4 z-40 flex w-72 max-w-[calc(100vw-2rem)] flex-col gap-2"
      aria-label="Live helper suggestions"
    >
      {bubbles.map((bubble, index) => (
        <div
          key={`${bubble.category}-${String(bubble.shownAt ?? index)}-${bubble.text}`}
          className="pointer-events-auto rounded-xl border border-[var(--card-border)] bg-[var(--card)] px-3 py-2.5 shadow-lg"
          onPointerDown={() => {
            cancelPress();
            pressTimer.current = setTimeout(() => {
              pressTimer.current = null;
              onMuteCategory(bubble.category);
            }, LONG_PRESS_MS);
          }}
          onPointerUp={cancelPress}
          onPointerLeave={cancelPress}
          onPointerCancel={cancelPress}
        >
          <p className="text-sm text-[var(--foreground)]">{bubble.text}</p>
          <p className="mt-0.5 text-xs capitalize text-[var(--muted)]">{bubble.category}</p>
          <div className="mt-2 flex items-center gap-2">
            <button
              type="button"
              onClick={() => onPin(bubble)}
              aria-pressed={bubble.pinned === true}
              className="btn-secondary px-2.5 py-1 text-xs"
            >
              {bubble.pinned ? 'Pinned' : 'Pin'}
            </button>
            <button
              type="button"
              onClick={() => onMuteCategory(bubble.category)}
              className="btn-secondary px-2.5 py-1 text-xs"
            >
              Mute {bubble.category}
            </button>
            <button
              type="button"
              aria-label="Dismiss bubble"
              onClick={() => onDismiss(bubble)}
              className="ml-auto text-[var(--muted)] hover:text-[var(--foreground)]"
            >
              ✕
            </button>
          </div>
          <p className="mt-1 text-[11px] text-[var(--muted)]">
            Long-press to mute this kind of question.
          </p>
        </div>
      ))}
    </div>
  );
}
