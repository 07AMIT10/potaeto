'use client';

import { useEffect, useState, useRef, useCallback, type ReactNode } from 'react';
import { AvatarFace } from '@/components/AvatarFace';
import { MessageContent } from '@/components/MessageContent';
import { VoiceInputButton } from '@/components/chat/VoiceInputButton';
import { useExpression } from '@/lib/expressions/useExpression';
import { useTalkingMouth } from '@/lib/expressions/useTalkingMouth';
import { useGaze } from '@/lib/expressions/useGaze';
import type { AvatarTemplateId } from '@/lib/avatar/template';
import type { ExpressionState } from '@/lib/expressions/types';
import Link from 'next/link';
import type { ChatCard } from '@/lib/core/types';
import type { PaperExplainerCard } from '@/modules/papers/lib/types';
import { MovementRouteCard } from '@/modules/movement/components/MovementRouteCard';

/**
 * Compact chat card for a generated paper explainer. Never mounts the
 * explainer iframe in the chat scrollback; clicking opens `/papers/view`.
 */
export function PaperChatCard({
  card,
  compact = false,
}: {
  card: PaperExplainerCard;
  compact?: boolean;
}) {
  return (
    <article
      data-testid={compact ? 'paper-explainer-card-compact' : 'paper-explainer-card'}
      className={`card min-w-0 ${compact ? 'p-2.5' : 'p-3.5'} transition-opacity hover:opacity-80`}
    >
      <Link href={card.href} className="flex min-h-11 items-center justify-between gap-3">
        <div className="min-w-0">
          <p className="text-[10px] font-semibold uppercase tracking-wide text-potato-600">
            Paper explainer
          </p>
          <h3
            title={card.title}
            className={`truncate font-semibold text-[var(--foreground)] ${
              compact ? 'text-xs' : 'text-sm'
            }`}
          >
            {card.title}
          </h3>
          <p className={`truncate text-[var(--muted)] ${compact ? 'text-[11px]' : 'text-xs'}`}>
            {card.subtitle}
          </p>
        </div>
        <span className="shrink-0 text-xs font-semibold text-potato-600">
          Open <span aria-hidden="true">›</span>
        </span>
      </Link>
    </article>
  );
}
import { memMark } from '@/lib/perf/mem-markers';

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface ChatMessage {
  role: 'user' | 'model';
  parts: string;
  proactive?: boolean;
  /** Client-side emoji reactions (not persisted to DB). */
  reactions?: string[];
  /** Ephemeral route/explainer cards attached to a live tool result. */
  cards?: ChatCard[];
}

export interface ChatBaseProps {
  messages: ChatMessage[];
  entityName: string;
  avatarTemplate?: AvatarTemplateId;
  loading: boolean;
  streaming: boolean;
  initialLoading: boolean;
  /** Latest chunk length for talking mouth animation. */
  latestChunkLength: number;
  /** Input value (controlled). */
  input: string;
  onInputChange: (value: string) => void;
  onSend: () => void;
  /** Disables input (e.g. trial exhausted). */
  inputDisabled?: boolean;
  /** Custom placeholder text. */
  inputPlaceholder?: string;
  /** Content rendered above the input (e.g. quick replies, trial message). */
  aboveInput?: ReactNode;
  /** Content rendered below the chat card (e.g. CTAs). */
  belowChat?: ReactNode;
  /** Content rendered in the header area. */
  headerContent?: ReactNode;
  /** Mood timeline or similar above messages. */
  aboveMessages?: ReactNode;
  /** Called when user reacts to a message. */
  onReaction?: (messageIndex: number, emoji: string) => void;
  /** Show regenerate button on last assistant message. */
  onRegenerate?: () => void;
  /** Speak a message aloud using voice synthesis. */
  onSpeak?: (text: string) => void;
  /** Min height for the chat container. */
  minHeight?: string;
  /** Max height for the chat container. */
  maxHeight?: string;
  /** Size of avatar face. */
  avatarSize?: number;
  /** Conversation key; changing it resets the render window to the last 100. */
  conversationId?: string;
  /** Toggle camera / Vision Companion HUD. */
  onToggleVision?: () => void;
  /** Screen position of Vision HUD for mascot gaze tracking. */
  hudPosition?: { x: number; y: number } | null;
  /** Whether Hands-Free voice listening is currently active */
  handsFreeActive?: boolean;
  /** Callback to pause Hands-Free listening */
  onPauseHandsFree?: () => void;
  /** Callback to switch back to 3D voice mode */
  onSwitchToVoiceMode?: () => void;
}

// ---------------------------------------------------------------------------
// Reaction emoji presets
// ---------------------------------------------------------------------------

const REACTION_EMOJIS = ['👍', '❤️', '😂', '😮', '😢', '🥰'];

/**
 * Off-screen message rows skip layout/paint until they scroll into the
 * messages viewport. `contain-intrinsic-size` supplies a placeholder height so
 * the scrollbar and `scrollIntoView` stay stable before a row is measured; the
 * `auto` keyword remembers the real height after the first render.
 *
 * This is a rendering hint only: within the mounted window every message stays
 * in order and fully selectable once visible.
 */
const OFFSCREEN_MESSAGE_CLASS =
  '[content-visibility:auto] [contain-intrinsic-size:auto_120px]';

/**
 * Number of transcript rows kept mounted by default. The full transcript still
 * lives in ChatUI state; this only bounds the DOM/React cost of long chats.
 * "Show earlier" widens the window by one step.
 */
const CHAT_RENDER_WINDOW = 100;

// ---------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------

export function ChatBase({
  messages,
  entityName,
  avatarTemplate = 'potato',
  loading,
  streaming,
  initialLoading,
  latestChunkLength,
  input,
  onInputChange,
  onSend,
  inputDisabled = false,
  inputPlaceholder,
  aboveInput,
  belowChat,
  headerContent,
  aboveMessages,
  onReaction,
  onRegenerate,
  onSpeak,
  minHeight,
  maxHeight,
  avatarSize = 32,
  conversationId,
  onToggleVision,
  hudPosition,
  handsFreeActive = false,
  onPauseHandsFree,
  onSwitchToVoiceMode,
}: ChatBaseProps) {
  const bottomRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const avatarRef = useRef<HTMLDivElement>(null);
  const [hoveredMessage, setHoveredMessage] = useState<number | null>(null);
  const [renderWindow, setRenderWindow] = useState(CHAT_RENDER_WINDOW);
  const previousMessageCountRef = useRef(messages.length);

  // -----------------------------------------------------------------------
  // Expression system
  // -----------------------------------------------------------------------
  const latestAssistantText =
    messages.length > 0 && messages[messages.length - 1].role === 'model'
      ? messages[messages.length - 1].parts
      : '';
  const expression = useExpression(latestAssistantText, streaming);

  // Talking mouth animation.
  const mouthOpen = useTalkingMouth(streaming, latestChunkLength);

  // Gaze tracking (focuses on HUD position when Vision Companion is active).
  const { gazeX, gazeY } = useGaze(avatarRef, hudPosition);

  // -----------------------------------------------------------------------
  // Render window
  // -----------------------------------------------------------------------

  // A conversation swap must not inherit a widened window from the previous
  // transcript.
  useEffect(() => {
    setRenderWindow(CHAT_RENDER_WINDOW);
  }, [conversationId]);

  // Reloads and new conversations shrink the transcript; collapse the window
  // so the next conversation starts at the 100-row default again.
  useEffect(() => {
    const previousCount = previousMessageCountRef.current;
    previousMessageCountRef.current = messages.length;
    if (messages.length < previousCount) {
      setRenderWindow(CHAT_RENDER_WINDOW);
    }
  }, [messages.length]);

  // Global index of the first mounted row. Hidden rows are older turns that
  // stay in ChatUI state but are not part of the default DOM.
  const windowOffset = Math.max(0, messages.length - renderWindow);
  const hiddenMessageCount = windowOffset;
  const visibleMessages = messages.slice(windowOffset);

  // -----------------------------------------------------------------------
  // Auto-scroll
  // -----------------------------------------------------------------------
  const scrollToBottom = useCallback(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, []);

  useEffect(() => {
    scrollToBottom();
  }, [messages.length, scrollToBottom]);

  // Renderer-memory marker: only the mounted chat bubbles cost DOM memory,
  // so report the window rather than the full transcript length.
  useEffect(() => {
    memMark('chat:mounted', visibleMessages.length);
  }, [visibleMessages.length]);

  // Focus input after loading completes, unless the composer is disabled.
  //
  // The approval modal blurs the composer on mount to close the on-screen
  // keyboard; focusing it here while that modal is up would immediately show
  // the IME again and push the action row off-screen on phones.
  useEffect(() => {
    if (!loading && !initialLoading && !inputDisabled) {
      inputRef.current?.focus();
    }
  }, [loading, initialLoading, inputDisabled]);

  // -----------------------------------------------------------------------
  // Render
  // -----------------------------------------------------------------------
  const containerStyle: React.CSSProperties = {};
  if (minHeight) containerStyle.minHeight = minHeight;
  if (maxHeight) containerStyle.maxHeight = maxHeight;

  return (
    <>
      <div
        className={`flex-1 flex flex-col overflow-hidden bg-[var(--card)] ${
          headerContent
            ? 'rounded-none sm:rounded-2xl border-0 sm:border sm:border-[var(--card-border)] sm:shadow-sm'
            : 'card'
        }`}
        style={containerStyle}
      >
        {/* Header */}
        {headerContent}

        {/* Hands-Free Live Voice Listening Status Banner in Classic Chat mode */}
        {handsFreeActive && (
          <div
            role="status"
            data-testid="classic-hands-free-banner"
            className="flex items-center justify-between gap-2 px-3 sm:px-4 py-1.5 bg-emerald-500/10 dark:bg-emerald-500/15 border-b border-emerald-500/20 text-xs text-emerald-800 dark:text-emerald-200 transition-all shrink-0 animate-fade-in"
          >
            <div className="flex items-center gap-2 min-w-0">
              <span className="relative flex h-2 w-2 shrink-0">
                <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-emerald-400 opacity-75" />
                <span className="relative inline-flex rounded-full h-2 w-2 bg-emerald-500" />
              </span>
              <span className="truncate font-medium">
                🎙️ Voice listening active (Hands-Free)
              </span>
            </div>
            <div className="flex items-center gap-1.5 shrink-0">
              {onPauseHandsFree && (
                <button
                  type="button"
                  onClick={onPauseHandsFree}
                  data-testid="classic-pause-hands-free-btn"
                  className="px-2 py-0.5 text-xs font-semibold rounded-md hover:bg-emerald-500/20 text-emerald-900 dark:text-emerald-100 transition-colors"
                  title="Pause Hands-Free voice listening"
                  aria-label="Pause Hands-Free voice listening"
                >
                  Pause
                </button>
              )}
              {onSwitchToVoiceMode && (
                <button
                  type="button"
                  onClick={onSwitchToVoiceMode}
                  data-testid="classic-switch-voice-btn"
                  className="px-2.5 py-0.5 text-xs font-semibold rounded-md bg-emerald-600 hover:bg-emerald-700 text-white shadow-xs transition-colors flex items-center gap-1"
                  title="Switch back to 3D Voice Mode"
                  aria-label="Switch back to 3D Voice Mode"
                >
                  <span aria-hidden>🥔</span>
                  <span>3D Voice</span>
                </button>
              )}
            </div>
          </div>
        )}

        {/* Mood timeline / above-messages slot */}
        {aboveMessages}

        {/* Messages area */}
        <div className="flex-1 overflow-y-auto p-4 sm:p-5 space-y-3 scrollbar-thin">
          {/* Initial loading */}
          {initialLoading && (
            <div className="flex justify-center py-8">
              <div className="flex gap-1.5">
                <span className="typing-dot" style={{ animationDelay: '0ms' }} />
                <span className="typing-dot" style={{ animationDelay: '150ms' }} />
                <span className="typing-dot" style={{ animationDelay: '300ms' }} />
              </div>
            </div>
          )}

          {/* Empty state */}
          {!initialLoading && messages.length === 0 && (
            <div className="flex flex-col items-center justify-center py-12 text-center">
              <div ref={avatarRef}>
                <AvatarFace
                  template={avatarTemplate}
                  expression="idle"
                  size={56}
                  className="mb-4 animate-potato-appear"
                />
              </div>
              <p className="text-sm text-[var(--muted)] max-w-xs">
                Start a conversation with {entityName}. They&apos;ll stay in character.
              </p>
            </div>
          )}

          {/* Older turns stay in state; the button widens the mounted window. */}
          {hiddenMessageCount > 0 && (
            <div className="flex justify-center pb-1">
              <button
                type="button"
                onClick={() => setRenderWindow((size) => size + CHAT_RENDER_WINDOW)}
                data-testid="show-earlier-messages"
                className="text-[11px] font-medium text-[var(--muted)] hover:text-potato-600 dark:hover:text-potato-400 bg-[var(--card)] border border-[var(--card-border)] rounded-full px-3 py-1 transition-colors"
              >
                Show earlier ({hiddenMessageCount} hidden)
              </button>
            </div>
          )}

          {/* Message list */}
          {visibleMessages.map((msg, localIndex) => {
            // Index into the full transcript: reactions, hover state, keys, and
            // the last-assistant marker must not depend on the window offset.
            const i = windowOffset + localIndex;
            const isLastAssistant = msg.role === 'model' && i === messages.length - 1;
            const isAssistant = msg.role === 'model';
            const isHovered = hoveredMessage === i;

            return (
              <div
                key={i}
                data-role={msg.role}
                data-testid="chat-message"
                className={`chat-message flex ${msg.role === 'user' ? 'justify-end' : 'justify-start'} animate-fade-in group relative ${OFFSCREEN_MESSAGE_CLASS}`}
                onMouseEnter={() => setHoveredMessage(i)}
                onMouseLeave={() => setHoveredMessage(null)}
              >
                {/* Avatar */}
                {isAssistant && (
                  <div className="flex-shrink-0 mr-2 self-end mb-1" ref={isLastAssistant ? avatarRef : undefined}>
                    {isLastAssistant ? (
                      <AvatarFace
                        template={avatarTemplate}
                        expression={expression.state}
                        intensity={expression.intensity}
                        size={avatarSize}
                        mouthOpenOverride={mouthOpen}
                        gazeX={gazeX}
                        gazeY={gazeY}
                      />
                    ) : (
                      <AvatarFace template={avatarTemplate} expression="idle" size={avatarSize} className="opacity-50" />
                    )}
                  </div>
                )}

                {/* Bubble */}
                <div className="relative max-w-[86%] sm:max-w-[72%]">
                  {/* Proactive label */}
                  {msg.proactive && isAssistant && (
                    <span className="inline-block text-[10px] font-medium text-potato-500 mb-1 uppercase tracking-wide">
                      {entityName} reached out
                    </span>
                  )}

                  <div
                    data-testid="chat-message-body"
                    className={`${
                      msg.role === 'user'
                        ? 'rounded-2xl rounded-br-md bg-potato-500 text-white px-4 py-2.5'
                        : 'rounded-2xl rounded-bl-md bg-[var(--card)] border border-[var(--card-border)] px-4 py-2.5'
                    }`}
                  >
                    <MessageContent text={msg.parts} isAssistant={isAssistant} />
                  </div>

                  {/* Route/explainer cards from a live tool result */}
                  {isAssistant && msg.cards && msg.cards.length > 0 && (
                    <div className="mt-1.5 space-y-1.5" data-testid="chat-message-cards">
                      {msg.cards.map((card) =>
                        card.type === 'paper_explainer' ? (
                          <PaperChatCard
                            key={`paper_explainer:${card.paperId}:${card.explainerId}`}
                            card={card}
                          />
                        ) : (
                          <MovementRouteCard
                            key={`${card.type}:${card.activityId}`}
                            card={card}
                          />
                        ),
                      )}
                    </div>
                  )}

                  {/* Speak button for assistant message */}
                  {isAssistant && msg.parts && (
                    <div className="flex items-center gap-1.5 mt-0.5 ml-1">
                      <button
                        type="button"
                        onClick={() => onSpeak?.(msg.parts)}
                        className="text-[11px] text-[var(--muted)] hover:text-potato-600 transition-colors inline-flex items-center gap-1 py-0.5 px-1.5 rounded-full hover:bg-[var(--card)]"
                        title="Listen to Potaeto"
                        aria-label="Listen to Potaeto"
                      >
                        <svg className="w-3.5 h-3.5" fill="none" stroke="currentColor" strokeWidth={2} viewBox="0 0 24 24">
                          <path strokeLinecap="round" strokeLinejoin="round" d="M15.536 8.464a5 5 0 010 7.072M5.586 15H4a1 1 0 01-1-1v-4a1 1 0 011-1h1.586l4.707-4.707C10.923 3.663 12 4.109 12 5v14c0 .891-1.077 1.337-1.707.707L5.586 15z" />
                        </svg>
                        <span>Listen</span>
                      </button>
                    </div>
                  )}

                  {/* Reactions display */}
                  {msg.reactions && msg.reactions.length > 0 && (
                    <div className="flex gap-0.5 mt-1">
                      {msg.reactions.map((emoji, ri) => (
                        <span
                          key={ri}
                          className="inline-flex items-center justify-center w-6 h-6 text-xs rounded-full bg-[var(--card)] border border-[var(--card-border)] shadow-sm animate-fade-in"
                        >
                          {emoji}
                        </span>
                      ))}
                    </div>
                  )}

                  {/* Reaction picker (on hover) */}
                  {isHovered && onReaction && (
                    <div className={`absolute ${msg.role === 'user' ? 'right-0' : 'left-10'} -bottom-7 z-10 flex gap-0.5 bg-[var(--card)] border border-[var(--card-border)] rounded-full px-1.5 py-0.5 shadow-lg animate-fade-in`}>
                      {REACTION_EMOJIS.map((emoji) => (
                        <button
                          key={emoji}
                          type="button"
                          className="w-6 h-6 text-xs rounded-full hover:bg-potato-100 dark:hover:bg-potato-900/30 transition-colors flex items-center justify-center"
                          onClick={(e) => {
                            e.stopPropagation();
                            onReaction(i, emoji);
                          }}
                          aria-label={`React with ${emoji}`}
                        >
                          {emoji}
                        </button>
                      ))}
                    </div>
                  )}

                  {/* Regenerate button */}
                  {isLastAssistant && !loading && onRegenerate && (
                    <button
                      type="button"
                      onClick={onRegenerate}
                      className="absolute -bottom-6 left-10 text-[10px] text-[var(--muted)] hover:text-potato-600 dark:hover:text-potato-400 flex items-center gap-1 transition-colors opacity-0 group-hover:opacity-100"
                      aria-label="Regenerate response"
                    >
                      <svg className="w-3 h-3" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                        <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15" />
                      </svg>
                      Regenerate
                    </button>
                  )}
                </div>
              </div>
            );
          })}

          {/* Streaming cursor */}
          {loading && streaming && messages[messages.length - 1]?.role === 'model' && messages[messages.length - 1].parts && (
            <div className="flex justify-start pl-10">
              <span className="inline-block w-1.5 h-4 bg-potato-400 rounded-full animate-pulse" />
            </div>
          )}

          {/* Typing indicator (pre-stream) */}
          {loading && !streaming && (
            <div className="flex justify-start animate-fade-in">
              <div className="flex-shrink-0 mr-2 self-end mb-1">
                <AvatarFace template={avatarTemplate} expression="idle" size={avatarSize} className="opacity-70" />
              </div>
              <div className="rounded-2xl rounded-bl-md bg-[var(--card)] border border-[var(--card-border)] px-4 py-3">
                <div className="flex gap-1.5">
                  <span className="typing-dot" style={{ animationDelay: '0ms' }} />
                  <span className="typing-dot" style={{ animationDelay: '150ms' }} />
                  <span className="typing-dot" style={{ animationDelay: '300ms' }} />
                </div>
              </div>
            </div>
          )}

          <div ref={bottomRef} />
        </div>

        {/* Input area */}
        <form
          className="p-3 sm:p-4 border-t border-[var(--card-border)] flex flex-col gap-2"
          onSubmit={(e) => { e.preventDefault(); onSend(); }}
        >
          {aboveInput}
          <div className="flex gap-2">
            <input
              ref={inputRef}
              type="text"
              value={input}
              onChange={(e) => onInputChange(e.target.value)}
              placeholder={inputPlaceholder ?? `Message ${entityName}...`}
              disabled={loading || inputDisabled}
              className="input-field flex-1"
            />
            <VoiceInputButton
              onTranscript={(transcribed) => {
                const combined = input ? `${input} ${transcribed}` : transcribed;
                onInputChange(combined);
              }}
              disabled={loading || inputDisabled}
            />
            {onToggleVision && (
              <button
                type="button"
                onClick={onToggleVision}
                disabled={loading || inputDisabled}
                aria-label="Open Vision HUD"
                title="Camera & Vision Companion"
                className="btn-ghost p-2 rounded-xl text-[var(--muted)] hover:text-potato-500 hover:bg-potato-500/10 transition-colors flex items-center justify-center"
              >
                <svg className="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M3 9a2 2 0 012-2h.93a2 2 0 001.664-.89l.812-1.22A2 2 0 0110.07 4h3.86a2 2 0 011.664.89l.812 1.22A2 2 0 0018.07 7H19a2 2 0 012 2v9a2 2 0 01-2 2H5a2 2 0 01-2-2V9z" />
                  <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M15 13a3 3 0 11-6 0 3 3 0 016 0z" />
                </svg>
              </button>
            )}
            <button
              type="submit"
              disabled={loading || inputDisabled || !input.trim()}
              className="btn-primary px-4"
              aria-label="Send"
            >
              <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 19V5m0 0l-7 7m7-7l7 7" />
              </svg>
            </button>
          </div>
        </form>
      </div>

      {/* Below chat slot (e.g. CTAs) */}
      {belowChat}
    </>
  );
}
