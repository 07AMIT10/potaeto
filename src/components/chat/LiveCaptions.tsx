'use client';

import React, { useState, useEffect, useMemo, useRef, useCallback } from 'react';

export interface LiveCaptionsProps {
  text: string;
  isStreaming?: boolean;
  isSpeaking?: boolean;
  onOpenChat?: () => void;
  className?: string;
  duplexMode?: boolean;
  isInterrupted?: boolean;
  backchannelText?: string | null;
  partialTranscript?: string | null;
}

/**
 * Clean raw markdown symbols, memory citations, and tags so speech captions read smoothly as spoken dialogue.
 */
export function cleanSpokenText(raw: string): string {
  if (!raw) return '';
  return raw
    // Strip reasoning tags e.g. <think>...</think>
    .replace(/<think>[\s\S]*?<\/think>/gi, '')
    // Strip markdown links [label](url) -> label
    .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
    // Strip bracketed memory citations & system tags like [potaeto-oss-repository-live-2026-11-13] or [model-restriction-...]
    .replace(/\[[a-zA-Z0-9_\-\.]+\]/g, '')
    // Remove code blocks
    .replace(/```[\s\S]*?```/g, '')
    .replace(/`([^`]+)`/g, '$1')
    // Remove bold and italic markdown formatting
    .replace(/\*\*(.*?)\*\*/g, '$1')
    .replace(/__(.*?)__/g, '$1')
    .replace(/\*(.*?)\*/g, '$1')
    .replace(/_(.*?)_/g, '$1')
    .replace(/~~(.*?)~~/g, '$1')
    // Remove headers
    .replace(/^#{1,6}\s+/gm, '')
    // Remove bullet points / numbered lists
    .replace(/^[-*•+]\s+/gm, '')
    .replace(/^\d+[\.\)]\s+/gm, '')
    // Remove blockquotes
    .replace(/^>\s+/gm, '')
    // Remove remaining HTML tags
    .replace(/<[^>]+>/g, '')
    // Normalize whitespace
    .replace(/\s+/g, ' ')
    .trim();
}

export function LiveCaptions({
  text,
  isStreaming = false,
  isSpeaking = false,
  onOpenChat,
  className = '',
  duplexMode = false,
  isInterrupted = false,
  backchannelText = null,
  partialTranscript = null,
}: LiveCaptionsProps) {
  // Toggle for [🗣️ Spell-out Speech], persisted to localStorage 'potaeto_spell_out' (default true)
  const [spellOut, setSpellOut] = useState<boolean>(true);
  const [activeWordIndex, setActiveWordIndex] = useState<number>(0);
  const [copied, setCopied] = useState<boolean>(false);
  const copyTimeoutRef = useRef<NodeJS.Timeout | null>(null);
  const containerRef = useRef<HTMLDivElement | null>(null);
  const activeWordRef = useRef<HTMLSpanElement | null>(null);

  // Load persisted spell-out preference on mount
  useEffect(() => {
    try {
      const stored = localStorage.getItem('potaeto_spell_out');
      if (stored !== null) {
        setSpellOut(stored !== 'false');
      }
    } catch {
      // Ignore localStorage access restrictions
    }
  }, []);

  const toggleSpellOut = useCallback(() => {
    setSpellOut((prev) => {
      const next = !prev;
      try {
        localStorage.setItem('potaeto_spell_out', String(next));
      } catch {
        // Fallback
      }
      return next;
    });
  }, []);

  // Clean markdown for spoken text display
  const cleanedText = useMemo(() => cleanSpokenText(text), [text]);

  // Split text into words
  const words = useMemo(() => {
    return cleanedText.split(/\s+/).filter(Boolean);
  }, [cleanedText]);

  // Handle word-by-word typewriter/karaoke progression
  useEffect(() => {
    if (!spellOut) {
      setActiveWordIndex(words.length > 0 ? words.length - 1 : 0);
      return;
    }

    if (words.length === 0) {
      setActiveWordIndex(0);
      return;
    }

    // Step through words with a cadence matching speech (~75ms per word)
    const interval = setInterval(() => {
      setActiveWordIndex((current) => {
        if (current < words.length - 1) {
          return current + 1;
        }
        return current;
      });
    }, 75);

    return () => clearInterval(interval);
  }, [words.length, spellOut, cleanedText]);

  // Reset activeWordIndex & scroll when a brand new text arrives
  const prevTextRef = useRef(cleanedText);
  useEffect(() => {
    if (cleanedText && !cleanedText.startsWith(prevTextRef.current.slice(0, 15))) {
      setActiveWordIndex(0);
      if (containerRef.current) {
        containerRef.current.scrollTop = 0;
      }
    }
    prevTextRef.current = cleanedText;
  }, [cleanedText]);

  // Auto-scroll to follow spoken word or streaming dialogue
  useEffect(() => {
    if (spellOut && activeWordRef.current && containerRef.current) {
      const activeEl = activeWordRef.current;
      const container = containerRef.current;
      const elTop = activeEl.offsetTop;
      const elHeight = activeEl.offsetHeight;
      const cTop = container.scrollTop;
      const cHeight = container.clientHeight;

      if (elTop < cTop || elTop + elHeight > cTop + cHeight) {
        if (typeof activeEl.scrollIntoView === 'function') {
          activeEl.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        }
      }
    } else if (!spellOut && containerRef.current) {
      containerRef.current.scrollTop = containerRef.current.scrollHeight;
    }
  }, [activeWordIndex, spellOut, words.length]);

  // Tap card to copy
  const handleCopy = useCallback(async () => {
    const toCopy = cleanedText || text;
    if (!toCopy.trim()) return;
    try {
      if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(toCopy);
      }
      setCopied(true);
      if (copyTimeoutRef.current) clearTimeout(copyTimeoutRef.current);
      copyTimeoutRef.current = setTimeout(() => {
        setCopied(false);
      }, 1800);
    } catch {
      // Ignore clipboard error
    }
  }, [cleanedText, text]);

  useEffect(() => {
    return () => {
      if (copyTimeoutRef.current) clearTimeout(copyTimeoutRef.current);
    };
  }, []);

  if (!cleanedText && !isStreaming && !isSpeaking) {
    return null;
  }

  const isLive = isStreaming || isSpeaking;

  return (
    <div
      role="region"
      aria-label="Live Speech Captions"
      className={`relative w-full max-w-md mx-auto rounded-2xl bg-[var(--card-bg)]/90 dark:bg-neutral-900/90 backdrop-blur-xl border border-[var(--card-border)]/70 dark:border-white/10 shadow-xl transition-all duration-300 overflow-hidden shrink-0 ${className}`}
    >
      {/* Top Header Bar */}
      <div className="flex items-center justify-between px-3.5 py-1.5 border-b border-[var(--card-border)]/40 text-xs select-none">
        <div className="flex items-center gap-1.5 flex-wrap">
          {duplexMode && (
            <span
              data-testid="captions-duplex-badge"
              className="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/30 shadow-xs"
            >
              ✨ Duplex Live
            </span>
          )}

          {isInterrupted && (
            <span
              data-testid="captions-interrupted-badge"
              className="px-2 py-0.5 rounded-full text-[10px] font-bold bg-rose-500/20 text-rose-700 dark:text-rose-300 border border-rose-500/40 animate-pulse"
            >
              ⚡ Interrupted
            </span>
          )}

          {backchannelText && (
            <span
              data-testid="captions-backchannel-badge"
              className="px-2 py-0.5 rounded-full text-[10px] font-medium bg-amber-500/15 text-amber-700 dark:text-amber-300 border border-amber-500/30"
            >
              👂 &quot;{backchannelText}&quot;
            </span>
          )}

          {isLive ? (
            <span className="flex items-center gap-1.5 text-emerald-600 dark:text-emerald-400 font-semibold tracking-wide text-[11px]">
              <span className="relative flex h-2 w-2">
                <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-emerald-400 opacity-75" />
                <span className="relative inline-flex rounded-full h-2 w-2 bg-emerald-500" />
              </span>
              {isSpeaking ? 'Speaking…' : 'Thinking…'}
            </span>
          ) : (
            <span className="text-[var(--muted)] flex items-center gap-1.5 font-medium text-[11px]">
              <span className="text-sm">🥔</span> Potaeto
            </span>
          )}

          {copied && (
            <span className="text-potato-600 dark:text-potato-400 font-medium text-[11px] animate-fade-in">
              Copied to clipboard!
            </span>
          )}
        </div>

        <div className="flex items-center gap-1">
          {/* Toggle [🗣️ Spell-out Speech] */}
          <button
            type="button"
            onClick={toggleSpellOut}
            aria-label="Toggle spell-out speech"
            title={spellOut ? 'Disable spell-out animation' : 'Enable spell-out animation'}
            className={`px-2 py-0.5 rounded-full text-[10px] font-semibold transition-all ${
              spellOut
                ? 'bg-potato-500/15 text-potato-700 dark:text-potato-300 border border-potato-500/30 shadow-xs'
                : 'text-[var(--muted)] hover:bg-[var(--card-border)]/30'
            }`}
          >
            ✨ Spell-out {spellOut ? 'ON' : 'OFF'}
          </button>

          {/* Copy Button */}
          <button
            type="button"
            onClick={handleCopy}
            className="btn-ghost p-1 rounded-full text-[var(--muted)] hover:text-[var(--foreground)] text-xs"
            title="Copy captions text"
            aria-label="Copy captions text"
          >
            📋
          </button>

          {/* Open full chat button */}
          {onOpenChat && (
            <button
              type="button"
              onClick={onOpenChat}
              className="btn-ghost px-2 py-0.5 rounded-full text-[10px] text-potato-600 dark:text-potato-400 hover:text-potato-700 font-semibold"
              title="Open full chat"
              aria-label="Open full chat"
            >
              Chat ↗
            </button>
          )}
        </div>
      </div>

      {/* Partial Live User Transcript Banner (Duplex Mode) */}
      {partialTranscript && (
        <div
          data-testid="captions-partial-transcript"
          className="px-3.5 py-1 bg-potato-500/10 border-b border-potato-500/20 text-xs text-potato-700 dark:text-potato-300 font-medium flex items-center justify-center gap-1.5 animate-pulse select-none"
        >
          <span>🎙️</span>
          <span className="italic truncate">&quot;{partialTranscript}&quot;</span>
        </div>
      )}

      {/* Captions Text Container (compact non-overflowing with auto-scroll) */}
      <div
        ref={containerRef}
        onClick={handleCopy}
        data-testid="live-captions-scroll-container"
        className="px-4 py-2.5 sm:py-3 text-sm sm:text-base leading-relaxed cursor-pointer select-text hover:bg-[var(--card-border)]/5 transition-colors max-h-[130px] sm:max-h-[150px] overflow-y-auto scrollbar-thin scroll-smooth"
        title="Click to copy text"
      >
        <span className="sr-only">{cleanedText}</span>
        {words.length === 0 ? (
          <span className="text-[var(--muted)] italic text-xs">...</span>
        ) : (
          <p
            data-testid="live-captions-text"
            aria-label={cleanedText}
            className="flex flex-wrap items-baseline m-0 text-center justify-center font-normal"
          >
            {words.map((word, idx) => {
              const isCurrent = spellOut && isLive && idx === activeWordIndex;
              const isPast = !spellOut || idx <= activeWordIndex || !isLive;

              return (
                <React.Fragment key={`${idx}-${word}`}>
                  <span
                    ref={isCurrent ? activeWordRef : undefined}
                    className={`inline-block mx-0.5 my-0.5 transition-all duration-100 ${
                      isCurrent
                        ? 'font-bold text-potato-600 dark:text-potato-300 bg-potato-500/20 px-1 py-0.5 rounded shadow-xs scale-105'
                        : isPast
                          ? 'text-[var(--foreground)]'
                          : 'text-[var(--muted)] opacity-35'
                    }`}
                  >
                    {word}
                  </span>
                  {idx < words.length - 1 ? ' ' : null}
                </React.Fragment>
              );
            })}
          </p>
        )}
      </div>
    </div>
  );
}
