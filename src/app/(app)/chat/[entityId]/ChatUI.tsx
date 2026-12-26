'use client';

import { useEffect, useState, useCallback, useMemo, useRef } from 'react';
import Link from 'next/link';
import { useCore } from '@/components/providers/CoreProvider';
import { resolveCoreBaseUrl } from '@/lib/core/config';
import { ulid } from '@/lib/core/ulid';
import { ChatBase, PaperChatCard, type ChatMessage } from '@/components/chat/ChatBase';
import { QuickReplies } from '@/components/QuickReplies';
import { MoodTimeline } from '@/components/MoodTimeline';
import { ChatSearch } from '@/components/ChatSearch';
import { ChatExport } from '@/components/ChatExport';
import { ModelPicker } from '@/components/ModelPicker';
import { ApprovalModal } from '@/components/chat/ApprovalModal';
import { playMessageSend, playMessageReceive, playReaction, isSoundEnabled, setSoundEnabled } from '@/lib/chat/sounds';
import {
  clearChatDraft,
  migrateChatDraft,
  readChatDraft,
  writeChatDraft,
} from '@/lib/chat/draft';
import { speechPlayer } from '@/modules/voice/lib/speech';
import { StreamingSpeechPlayer, describeTtsEngine } from '@/modules/voice/lib/streaming-speech';
import {
  VOICE_AUTH_REQUIRED_EVENT,
  VOICE_AUTH_REQUIRED_MESSAGE,
} from '@/modules/voice/lib/auth';
import { sendNotification } from '@/lib/native/notifications';
import type { AvatarTemplateId } from '@/lib/avatar/template';
import { Potato3DCanvas, type Potato3DCanvasHandle } from '@/components/avatar/Potato3DCanvas';
import { LiveCaptions } from '@/components/chat/LiveCaptions';
import { MovementRouteCard } from '@/modules/movement/components/MovementRouteCard';
import type { ChatCard } from '@/lib/core/types';
import { VoiceAmbientOrb } from '@/components/chat/VoiceAmbientOrb';
import { useExpression } from '@/lib/expressions/useExpression';
import { useTalkingMouth } from '@/lib/expressions/useTalkingMouth';
import { TaskWorkflowDrawer } from '@/components/tasks/TaskWorkflowDrawer';
import { VisionCompanionHUD } from '@/components/chat/VisionCompanionHUD';
import { VoiceStudioModal } from '@/components/chat/VoiceStudioModal';
import {
  ServerConnectionModal,
  ServerConnectionButton,
} from '@/components/chat/ServerConnectionModal';
import {
  HandsFreeVoiceController,
  type HandsFreeState,
} from '@/modules/voice/lib/hands-free-controller';

export interface VoicePersona {
  id: string;
  name: string;
  description: string;
}

export const VOICE_PERSONAS: VoicePersona[] = [
  {
    id: 'kokoro:af_bella+af_heart',
    name: 'Kokoro Blended (Studio 24kHz)',
    description: 'StyleTTS2 + ISTFTNet 65/35 Bella & Heart blend',
  },
  {
    id: 'kokoro:af_heart',
    name: 'Kokoro Heart (Warm 24kHz)',
    description: '24kHz warm, expressive companion voice',
  },
  {
    id: 'kokoro:af_bella',
    name: 'Kokoro Bella (Crisp 24kHz)',
    description: '24kHz crisp, articulate executive voice',
  },
  {
    id: 'supertonic:expressive',
    name: 'SuperTonic 3 (Expressive)',
    description: '99M flow-matching tonality-shaped voice',
  },
  {
    id: 'en_US-lessac-medium',
    name: 'Piper (Low Latency)',
    description: '16kHz lightweight on-device synthesis',
  },
];

function VoicePersonaPicker({
  selectedVoice,
  onSelectVoice,
  onOpenStudio,
}: {
  selectedVoice: string;
  onSelectVoice: (id: string) => void;
  onOpenStudio: () => void;
}) {
  const currentPersona = VOICE_PERSONAS.find((vp) => vp.id === selectedVoice) || {
    name: selectedVoice.startsWith('supertonic')
      ? `SuperTonic (${selectedVoice.replace('supertonic:', '')})`
      : selectedVoice.includes('piper') || selectedVoice.includes('en_US-')
        ? 'Piper 16k'
        : 'Kokoro 24k',
  };

  return (
    <div className="relative inline-flex items-center gap-1">
      <button
        type="button"
        onClick={onOpenStudio}
        data-testid="open-voice-studio-btn"
        title="Open Voice & Audio Studio to customize Engine, Tonality, Pacing, and Preview"
        aria-label="Open Voice Studio"
        className="text-[11px] font-medium bg-[var(--card-bg)] text-[var(--foreground)] border border-[var(--card-border)]/70 hover:border-potato-400 rounded-lg px-2 py-1 flex items-center gap-1 cursor-pointer transition-all max-w-[125px] sm:max-w-[165px] truncate shadow-2xs"
      >
        <span className="truncate">{currentPersona.name.split('(')[0].trim()}</span>
        <span className="text-[10px] text-potato-500 opacity-80 shrink-0">⚙️</span>
      </button>
      <select
        value={selectedVoice}
        onChange={(e) => onSelectVoice(e.target.value)}
        aria-label="Voice Persona"
        title="Quick Select TTS Voice Engine"
        data-testid="voice-persona-picker"
        className="sr-only"
      >
        {VOICE_PERSONAS.map((vp) => (
          <option key={vp.id} value={vp.id} title={vp.description}>
            {vp.name}
          </option>
        ))}
      </select>
    </div>
  );
}

function HandsFreeToggle({
  enabled,
  onToggle,
}: {
  enabled: boolean;
  onToggle: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onToggle}
      className={`px-2 min-[380px]:px-2.5 py-1 rounded-full text-xs font-semibold flex items-center gap-1.5 transition-all border shrink-0 ${
        enabled
          ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/40 shadow-xs'
          : 'bg-[var(--card-bg)] text-[var(--muted)] border-[var(--card-border)]/60 hover:text-[var(--foreground)] hover:border-potato-400'
      }`}
      aria-label={enabled ? 'Disable Auto Hands-Free' : 'Enable Auto Hands-Free'}
      title={
        enabled
          ? 'Auto Hands-Free is active (continuous conversation without tapping)'
          : 'Enable Auto Hands-Free Mode'
      }
      aria-pressed={enabled}
      data-testid="hands-free-toggle-btn"
    >
      <span className="relative flex h-2 w-2 shrink-0">
        {enabled && (
          <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-emerald-400 opacity-75" />
        )}
        <span
          className={`relative inline-flex rounded-full h-2 w-2 ${
            enabled ? 'bg-emerald-500' : 'bg-gray-400 opacity-60'
          }`}
        />
      </span>
      <span className="whitespace-nowrap">🎙️ Auto</span>
    </button>
  );
}

interface ChatUIProps {
  entityId: string;
  entityName: string;
  avatarTemplate?: AvatarTemplateId;
}

function SoundToggle() {
  const [enabled, setEnabled] = useState(true);

  useEffect(() => {
    setEnabled(isSoundEnabled());
  }, []);

  return (
    <button
      type="button"
      onClick={() => {
        const next = !enabled;
        setEnabled(next);
        setSoundEnabled(next);
      }}
      className="btn-ghost p-2 text-[var(--muted)]"
      aria-label={enabled ? 'Mute sounds' : 'Enable sounds'}
      title={enabled ? 'Mute sounds' : 'Enable sounds'}
    >
      {enabled ? (
        <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M15.536 8.464a5 5 0 010 7.072m2.828-9.9a9 9 0 010 12.728M5.586 15H4a1 1 0 01-1-1v-4a1 1 0 011-1h1.586l4.707-4.707C10.923 3.663 12 4.109 12 5v14c0 .891-1.077 1.337-1.707.707L5.586 15z" />
        </svg>
      ) : (
        <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M5.586 15H4a1 1 0 01-1-1v-4a1 1 0 011-1h1.586l4.707-4.707C10.923 3.663 12 4.109 12 5v14c0 .891-1.077 1.337-1.707.707L5.586 15z" />
          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M17 14l2-2m0 0l2-2m-2 2l-2-2m2 2l2 2" />
        </svg>
      )}
    </button>
  );
}

const MAX_ROUTE_CARDS = 3;

/** Only these tools may attach route cards to a chat message. */
const MOVEMENT_CARD_TOOLS = new Set(['movement_get', 'movement_route']);
/** Papers tools may attach lightweight paper_explainer cards. */
function isPaperCardTool(toolName: string): boolean {
  return toolName === 'paper' || toolName.startsWith('paper_') || toolName.startsWith('papers_');
}

function isSafeInAppHref(href: unknown): href is string {
  if (typeof href !== 'string') return false;
  // WHATWG URL parsing folds "\" into "/", so "/\host" is protocol-relative
  // too. Reject backslashes outright before checking the single "/" prefix.
  if (href.includes('\\')) return false;
  return href.startsWith('/') && !href.startsWith('//');
}

/**
 * Validate one card reference. Cards carry display strings only, and the href
 * must be an in-app absolute path: reject external schemes and
 * protocol-relative (`//host`) links so a card can never escape the Tauri shell.
 */
function readMovementCard(raw: unknown): ChatCard | null {
  if (!raw || typeof raw !== 'object') return null;
  const card = raw as Record<string, unknown>;
  if (card.type === 'paper_explainer') {
    if (typeof card.paperId !== 'string' || !card.paperId) return null;
    if (typeof card.explainerId !== 'string' || !card.explainerId) return null;
    if (typeof card.title !== 'string' || typeof card.subtitle !== 'string') return null;
    if (!isSafeInAppHref(card.href)) return null;
    return {
      type: 'paper_explainer',
      paperId: card.paperId,
      explainerId: card.explainerId,
      title: card.title,
      subtitle: card.subtitle,
      href: card.href,
    };
  }
  if (card.type !== 'movement_route') return null;
  if (typeof card.activityId !== 'string' || !card.activityId) return null;
  if (typeof card.title !== 'string' || typeof card.subtitle !== 'string') return null;
  if (!isSafeInAppHref(card.href)) return null;
  return {
    type: 'movement_route',
    activityId: card.activityId,
    title: card.title,
    subtitle: card.subtitle,
    href: card.href,
  };
}

function cardKey(card: ChatCard): string {
  return card.type === 'paper_explainer'
    ? `paper_explainer:${card.paperId}:${card.explainerId}`
    : `movement_route:${card.activityId}`;
}

function readMovementCardsFromArray(rawCards: unknown): ChatCard[] {
  if (!Array.isArray(rawCards)) return [];
  const cards: ChatCard[] = [];
  for (const raw of rawCards) {
    const card = readMovementCard(raw);
    if (!card) continue;
    cards.push(card);
    if (cards.length === MAX_ROUTE_CARDS) break;
  }
  return cards;
}

/**
 * Read card references out of a tool result. Only a successful result from a
 * movement or papers tool yields cards.
 */
function readMovementCards(toolName: unknown, result: unknown): ChatCard[] {
  if (typeof toolName !== 'string') return [];
  if (!MOVEMENT_CARD_TOOLS.has(toolName) && !isPaperCardTool(toolName)) return [];
  if (!result || typeof result !== 'object') return [];
  const payload = result as Record<string, unknown>;
  if (payload.ok !== true) return [];
  return readMovementCardsFromArray(payload.cards);
}

/** Re-validate cards that came back from IndexedDB after a reload or sync. */
function readPersistedCards(meta: unknown): ChatCard[] {
  if (!meta || typeof meta !== 'object') return [];
  return readMovementCardsFromArray((meta as Record<string, unknown>).cards);
}

export function ChatUI({ entityId, entityName, avatarTemplate = 'potato' }: ChatUIProps) {
  const { client, db, conversationId, syncVersion, online } = useCore();
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [input, setInput] = useState('');
  const [loading, setLoading] = useState(false);
  const [streaming, setStreaming] = useState(false);
  const [initialLoading, setInitialLoading] = useState(true);
  const [latestChunkLength, setLatestChunkLength] = useState(0);
  const [viewMode, setViewMode] = useState<'voice' | 'classic'>('voice');
  const [isSpeaking, setIsSpeaking] = useState(false);
  const [isExecutiveDrawerOpen, setIsExecutiveDrawerOpen] = useState(false);
  const [handsFreeMode, setHandsFreeMode] = useState<boolean>(false);
  const [handsFreeState, setHandsFreeState] = useState<HandsFreeState>('idle');
  const [selectedVoice, setSelectedVoice] = useState<string>('kokoro:af_bella+af_heart');
  const [speechSpeed, setSpeechSpeed] = useState<number>(1.0);
  const [speechEngine, setSpeechEngine] = useState<string | null>(null);
  const [isVoiceStudioOpen, setIsVoiceStudioOpen] = useState<boolean>(false);
  const [isServerSettingsOpen, setIsServerSettingsOpen] = useState<boolean>(false);
  const [isVisionHUDOpen, setIsVisionHUDOpen] = useState<boolean>(false);
  const [hudScreenPosition, setHudScreenPosition] = useState<{ x: number; y: number } | null>(null);
  const [isOverflowOpen, setIsOverflowOpen] = useState<boolean>(false);
  const [voiceAuthMessage, setVoiceAuthMessage] = useState<string | null>(null);
  const overflowMenuRef = useRef<HTMLDivElement | null>(null);
  const overflowBtnRef = useRef<HTMLButtonElement | null>(null);
  const streamingSpeechRef = useRef<StreamingSpeechPlayer | null>(null);

  // Current composer text survives a remount within 10 minutes. The entity id
  // is a fallback until CoreProvider has a conversation id; a late id migrates
  // the entity-scoped draft so it cannot be orphaned.
  const draftId = conversationId ?? entityId;
  const hydratedDraftIdRef = useRef<string | null>(null);
  const skipNextDraftSaveRef = useRef(false);

  useEffect(() => {
    const previous = hydratedDraftIdRef.current;
    if (previous && previous !== draftId) {
      migrateChatDraft(previous, draftId);
    }
    const restored = readChatDraft(draftId);
    if (restored) {
      skipNextDraftSaveRef.current = true;
      setInput(restored);
    }
    hydratedDraftIdRef.current = draftId;
  }, [draftId]);

  useEffect(() => {
    if (hydratedDraftIdRef.current !== draftId) return;
    if (skipNextDraftSaveRef.current) {
      skipNextDraftSaveRef.current = false;
      return;
    }
    writeChatDraft(draftId, input);
  }, [draftId, input]);

  // Close overflow menu on outside click or Escape
  useEffect(() => {
    if (!isOverflowOpen) return;
    const handleClickOutside = (e: MouseEvent | TouchEvent) => {
      const target = e.target as Node;
      if (
        overflowMenuRef.current &&
        !overflowMenuRef.current.contains(target) &&
        overflowBtnRef.current &&
        !overflowBtnRef.current.contains(target)
      ) {
        setIsOverflowOpen(false);
      }
    };
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setIsOverflowOpen(false);
        overflowBtnRef.current?.focus();
      }
    };
    document.addEventListener('mousedown', handleClickOutside);
    document.addEventListener('touchstart', handleClickOutside);
    window.addEventListener('keydown', handleKeyDown);
    return () => {
      document.removeEventListener('mousedown', handleClickOutside);
      document.removeEventListener('touchstart', handleClickOutside);
      window.removeEventListener('keydown', handleKeyDown);
    };
  }, [isOverflowOpen]);

  // Surface one re-pair message when any voice caller reports a 401.
  useEffect(() => {
    const onAuthRequired = (event: Event) => {
      const detail = (event as CustomEvent<{ message?: string }>).detail;
      setVoiceAuthMessage(detail?.message ?? VOICE_AUTH_REQUIRED_MESSAGE);
    };
    window.addEventListener(VOICE_AUTH_REQUIRED_EVENT, onAuthRequired);
    return () => window.removeEventListener(VOICE_AUTH_REQUIRED_EVENT, onAuthRequired);
  }, []);

  const mascot3DGazeTarget = useMemo(() => {
    if (!hudScreenPosition || typeof window === 'undefined') return null;
    const gx = (hudScreenPosition.x / window.innerWidth) * 2 - 1;
    const gy = -((hudScreenPosition.y / window.innerHeight) * 2 - 1);
    return { x: Math.max(-1, Math.min(1, gx)), y: Math.max(-1, Math.min(1, gy)) };
  }, [hudScreenPosition]);

  const handleVisionAnalyze = useCallback((result: { description: string }) => {
    if (result.description) {
      setInput((prev) => (prev ? `${prev}\n[Vision: ${result.description}]` : `Look at this: ${result.description}`));
    }
  }, []);

  // A message that is cached/queued but has no assistant answer yet. The
  // banner lets the user retry the turn after reconnecting instead of leaving
  // a silent gap (a full offline agent turn is out of scope for Release 1).
  const [awaitingReply, setAwaitingReply] = useState<{ text: string; clientMessageId: string } | null>(null);
  // Index of the assistant row owned by the current turn. A send or a failed
  // turn must never fall back to the previous assistant row's voice cards.
  const [cardsTurnStart, setCardsTurnStart] = useState(0);
  const messagesRef = useRef<ChatMessage[]>([]);
  messagesRef.current = messages;
  const [activeApproval, setActiveApproval] = useState<{
    id: string;
    tool_name: string;
    arguments: Record<string, unknown>;
    expires_at?: number;
  } | null>(null);
  const [approvalLoading, setApprovalLoading] = useState(false);
  const [approvalStatus, setApprovalStatus] = useState<string | null>(null);
  // The turn that raised the approval modal. Resolving it with "approved"
  // replays this turn with the same client message id so the core dedupes the
  // user message and the now-approved tool call executes.
  const pendingTurnRef = useRef<{ text: string; clientMessageId: string } | null>(null);
  const avatar3DRef = useRef<Potato3DCanvasHandle | null>(null);
  const handsFreeControllerRef = useRef<HandsFreeVoiceController | null>(null);

  // Load preferences from localStorage
  useEffect(() => {
    try {
      const saved = localStorage.getItem('potaeto_chat_view_mode');
      if (saved === 'classic' || saved === 'voice') {
        setViewMode(saved);
      }
      const savedHandsFree = localStorage.getItem('potaeto_voice_hands_free_mode');
      if (savedHandsFree !== null) {
        setHandsFreeMode(savedHandsFree === 'true');
      }
      const savedVoice = localStorage.getItem('potaeto_voice_persona');
      if (savedVoice) {
        setSelectedVoice(savedVoice);
      }
      const savedSpeed = localStorage.getItem('potaeto_voice_speed');
      if (savedSpeed) {
        const parsed = parseFloat(savedSpeed);
        if (!isNaN(parsed) && parsed >= 0.5 && parsed <= 2.0) {
          setSpeechSpeed(parsed);
        }
      }
    } catch {
      // Fallback
    }
  }, []);

  const handleToggleMode = useCallback((mode: 'voice' | 'classic') => {
    setViewMode(mode);
    try {
      localStorage.setItem('potaeto_chat_view_mode', mode);
    } catch {
      // Fallback
    }
  }, []);

  const handleToggleHandsFree = useCallback(() => {
    setHandsFreeMode((prev) => {
      const next = !prev;
      try {
        localStorage.setItem('potaeto_voice_hands_free_mode', String(next));
      } catch {
        // Fallback
      }
      return next;
    });
  }, []);

  const handleSelectVoice = useCallback((voiceId: string) => {
    setSelectedVoice(voiceId);
    try {
      localStorage.setItem('potaeto_voice_persona', voiceId);
    } catch {
      // Fallback
    }
  }, []);

  const handleSpeedChange = useCallback((newSpeed: number) => {
    setSpeechSpeed(newSpeed);
    try {
      localStorage.setItem('potaeto_voice_speed', String(newSpeed));
    } catch {
      // Fallback
    }
  }, []);

  // Poll speech player speaking state for reactive avatar expressions
  useEffect(() => {
    const interval = setInterval(() => {
      setIsSpeaking(
        speechPlayer.isSpeaking() || streamingSpeechRef.current?.isSpeaking() === true
      );
    }, 150);
    return () => clearInterval(interval);
  }, []);

  // One streaming player owns one AudioContext for the whole chat surface;
  // release it when the view unmounts so mobile browsers keep granting contexts.
  useEffect(() => {
    return () => {
      streamingSpeechRef.current?.dispose();
      streamingSpeechRef.current = null;
      speechPlayer.stop();
    };
  }, []);

  const getStreamingSpeech = useCallback((): StreamingSpeechPlayer => {
    if (!streamingSpeechRef.current) {
      streamingSpeechRef.current = new StreamingSpeechPlayer({
        onAuthError: setVoiceAuthMessage,
      });
    }
    return streamingSpeechRef.current;
  }, []);

  const stopAllSpeech = useCallback(() => {
    speechPlayer.stop();
    streamingSpeechRef.current?.stop();
  }, []);

  // Check for any pending unexpired approvals on load or reconnect
  useEffect(() => {
    if (!online || typeof client.getPendingApprovals !== 'function') return;
    let cancelled = false;
    (async () => {
      try {
        const pending = await client.getPendingApprovals();
        if (cancelled) return;
        if (pending && pending.length > 0) {
          const first = pending[0];
          setActiveApproval({
            id: first.id,
            tool_name: first.tool_name,
            arguments: first.arguments,
            expires_at: first.expires_at,
          });
        }
      } catch {
        // Core offline or unauthenticated
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [client, online]);

  // -----------------------------------------------------------------------
  // Load history from the local IndexedDB cache
  // -----------------------------------------------------------------------
  useEffect(() => {
    if (!conversationId) {
      setInitialLoading(false);
      return;
    }
    let cancelled = false;
    (async () => {
      try {
        const rows = await db.messages
          .where('conversationId')
          .equals(conversationId)
          .sortBy('createdAt');
        if (cancelled) return;
        setMessages(
          rows.map((m) => {
            const cards = readPersistedCards(m.meta);
            return {
              role: m.role === 'assistant' ? 'model' : 'user',
              parts: m.content,
              ...(cards.length > 0 ? { cards } : {}),
            };
          })
        );
      } finally {
        if (!cancelled) setInitialLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [db, conversationId, syncVersion]);

  // -----------------------------------------------------------------------
  // Send message: persist to cache + outbox, then stream (best-effort)
  // -----------------------------------------------------------------------
  const streamTurn = useCallback(
    async (text: string, { clientMessageId, addUser }: { clientMessageId?: string; addUser: boolean }) => {
      if (!conversationId) return;

      // Pin the assistant row this turn owns. The voice view shows cards from
      // the newest row; while a new turn starts (or after it fails) the
      // previous row's cards must stay hidden.
      const pending = messagesRef.current;
      let turnStart = pending.length + (addUser ? 1 : 0);
      if (!addUser && pending[pending.length - 1]?.role === 'model') {
        // Callers replace a trailing assistant row (approval resume, retry,
        // regenerate) in a queued update, so the new row lands one earlier.
        turnStart -= 1;
      }
      setCardsTurnStart(turnStart);

      const messageId = clientMessageId ?? ulid();
      const now = new Date().toISOString();
      // A voice/hands-free turn is spoken by Kokoro, so ask the model for
      // emoji-free, spoken-style output. Classic text chat stays unchanged.
      const voiceMode = viewMode === 'voice' || handsFreeMode;

      // A fresh user turn owns the approval resume state. A stale pending
      // approval must never replay an older turn's text.
      if (addUser) {
        pendingTurnRef.current = null;
      }

      if (addUser) {
        setMessages((m) => [...m, { role: 'user', parts: text }]);
      }
      playMessageSend();
      setLoading(true);
      setStreaming(false);
      setLatestChunkLength(0);

      // Offline-first: cache the user message and queue it for sync. The
      // outbox entry is removed below only if this turn actually streams.
      if (addUser) {
        await db.messages.put({ id: messageId, conversationId, role: 'user', content: text, createdAt: now });
        await db.outbox.add({
          idempotencyKey: messageId,
          entityType: 'message',
          entityId: messageId,
          baseRev: 0,
          payload: { agent_id: entityId, content: text, role: 'user', channel: 'app' },
          createdAt: now,
        });
      }

      let full = '';
      let assistantId: string | null = null;
      const turnCards: ChatCard[] = [];
      setMessages((m) => [...m, { role: 'model', parts: '' }]);
      setStreaming(true);

      const speechStream = isSoundEnabled() ? getStreamingSpeech() : null;
      if (speechStream) {
        speechStream.startStream({
          voice: selectedVoice,
          rate: speechSpeed,
          onEngine: setSpeechEngine,
        });
        handsFreeControllerRef.current?.notifyAssistantSpeaking();
      } else {
        streamingSpeechRef.current?.stop();
      }

      try {
        for await (const event of client.chatStream({ conversationId, message: text, clientMessageId: messageId, voiceMode })) {
          if (event.type === 'token') {
            const chunk = typeof event.data.text === 'string' ? event.data.text : '';
            full += chunk;
            setLatestChunkLength(chunk.length);
            speechStream?.push(chunk);
            setMessages((m) => {
              const next = [...m];
              const last = next[next.length - 1];
              if (last.role === 'model') next[next.length - 1] = { ...last, parts: full };
              return next;
            });
          } else if (event.type === 'tool_result') {
            // Movement tools return small card references. Attach them to the
            // assistant message that is streaming right now so the card is
            // tappable before the turn finishes.
            const cards = readMovementCards(event.data.name, event.data.result);
            if (cards.length > 0) {
              // Mirror the same capped, deduped set in the local cache row.
              for (const card of cards) {
                if (turnCards.length === MAX_ROUTE_CARDS) break;
                if (!turnCards.some((c) => cardKey(c) === cardKey(card))) {
                  turnCards.push(card);
                }
              }
              setMessages((m) => {
                const next = [...m];
                const last = next[next.length - 1];
                if (!last || last.role !== 'model') return m;
                const existing = last.cards ?? [];
                const merged = [...existing];
                for (const card of cards) {
                  if (!merged.some((c) => cardKey(c) === cardKey(card))) {
                    merged.push(card);
                  }
                }
                const capped = merged.slice(0, MAX_ROUTE_CARDS);
                if (
                  capped.length === existing.length &&
                  capped.every((card, index) => card === existing[index])
                ) {
                  return m;
                }
                next[next.length - 1] = { ...last, cards: capped };
                return next;
              });
            }
          } else if (event.type === 'approval_required' || event.type === 'tool_approval_required') {
            const approvalId = String(event.data.approval_id ?? event.data.id ?? '');
            const toolName = String(event.data.tool_name ?? '');
            const args = (event.data.arguments as Record<string, unknown>) ?? {};
            const expiresAt = typeof event.data.expires_at === 'number' ? event.data.expires_at : undefined;
            // The stream ends here while the tool waits for a decision. Keep
            // this turn so an approval can replay it against the resolved
            // action hash instead of making the user retype the request.
            pendingTurnRef.current = { text, clientMessageId: messageId };
            setApprovalStatus(null);
            setActiveApproval({
              id: approvalId,
              tool_name: toolName,
              arguments: args,
              expires_at: expiresAt,
            });
            void sendNotification({
              title: 'Approval Required',
              body: 'A tool call requires your approval.',
            });
          } else if (event.type === 'done') {
            assistantId = typeof event.data.message_id === 'string' ? event.data.message_id : null;
          } else if (event.type === 'error') {
            const message = String(event.data.message ?? event.data.code ?? 'unknown error');
            if (!full) {
              full = `Error: ${message}`;
              setMessages((m) => {
                const next = [...m];
                const last = next[next.length - 1];
                if (last.role === 'model') next[next.length - 1] = { ...last, parts: full };
                return next;
              });
            }
          }
        }

        // The turn streamed and the loop persisted the user message
        // server-side (deduped by client_message_id), so drop the outbox entry.
        await db.outbox.delete(messageId);
        if (full) {
          await db.messages.put({
            id: assistantId ?? `${messageId}:assistant`,
            conversationId,
            role: 'assistant',
            content: full,
            createdAt: new Date().toISOString(),
            ...(turnCards.length > 0 ? { meta: { cards: turnCards } } : {}),
          });
        }
        setAwaitingReply(null);
        playMessageReceive();
        if (speechStream) {
          try {
            await speechStream.flush();
          } finally {
            handsFreeControllerRef.current?.notifyAssistantSpeechEnded();
          }
        } else {
          handsFreeControllerRef.current?.notifyAssistantSpeechEnded();
        }
      } catch {
        speechStream?.stop();
        // Offline or stream failure: keep the outbox entry so flush() pushes it
        // on reconnect. Remove the empty assistant placeholder (no reply
        // arrived) and surface the queued message through the banner instead.
        handsFreeControllerRef.current?.notifyAssistantSpeechEnded();
        setMessages((m) => {
          const next = [...m];
          const last = next[next.length - 1];
          if (last.role === 'model' && !last.parts) next.pop();
          return next;
        });
        if (!full) setAwaitingReply({ text, clientMessageId: messageId });
      } finally {
        setStreaming(false);
        setLoading(false);
      }
    },
    [client, db, conversationId, entityId, selectedVoice, speechSpeed, getStreamingSpeech, viewMode, handsFreeMode]
  );

  const streamTurnRef = useRef(streamTurn);
  useEffect(() => {
    streamTurnRef.current = streamTurn;
  });

  // The approval turn ends without reply text, leaving an empty assistant
  // bubble behind. Drop it when the turn is dismissed or rejected so the
  // transcript does not accumulate blank bubbles.
  const dropTrailingEmptyModelMessage = useCallback(() => {
    setMessages((m) => {
      const next = [...m];
      const last = next[next.length - 1];
      if (last && last.role === 'model' && !last.parts) next.pop();
      return next;
    });
  }, []);

  // Resolve a pending tool approval. Approving replays the interrupted turn
  // once with the same client message id: the core dedupes the user message
  // and the approved action hash lets the tool call execute.
  const handleResolveApproval = useCallback(
    async (decision: 'approved' | 'rejected') => {
      if (!activeApproval) return;
      const approvalId = activeApproval.id;
      setApprovalLoading(true);
      try {
        await client.resolveApproval(approvalId, decision);
        setActiveApproval(null);

        const turn = pendingTurnRef.current;
        // One decision consumes one remembered turn; a resumed turn that asks
        // for another approval stores its own text again.
        pendingTurnRef.current = null;

        if (decision === 'rejected') {
          dropTrailingEmptyModelMessage();
          setApprovalStatus('Approval rejected — the tool call was not run.');
          return;
        }

        if (!turn) {
          setApprovalStatus(
            'Approval recorded, but this turn is no longer available to resume. Send your message again to continue.'
          );
          return;
        }

        // The approval turn ended without reply text; drop its empty
        // placeholder so the resumed turn owns a single assistant bubble.
        dropTrailingEmptyModelMessage();
        setApprovalStatus(null);
        void streamTurnRef.current(turn.text, {
          clientMessageId: turn.clientMessageId,
          addUser: false,
        });
      } finally {
        setApprovalLoading(false);
      }
    },
    [client, activeApproval, dropTrailingEmptyModelMessage]
  );

  // Dismiss the modal without resolving: the core keeps the approval pending
  // until it is decided or expires, so this turn can no longer be resumed and
  // its empty assistant placeholder is removed.
  const handleDismissApproval = useCallback(() => {
    setActiveApproval(null);
    pendingTurnRef.current = null;
    dropTrailingEmptyModelMessage();
  }, [dropTrailingEmptyModelMessage]);

  // Manage Hands-Free Voice Controller lifecycle
  useEffect(() => {
    if (!handsFreeMode) {
      if (handsFreeControllerRef.current) {
        handsFreeControllerRef.current.stop();
        handsFreeControllerRef.current = null;
      }
      setHandsFreeState('idle');
      return;
    }

    const controller = new HandsFreeVoiceController({
      silenceHangoverMs: 750,
      echoGuardMs: 200,
      speechThreshold: 0.008,
      bargeInThreshold: 0.04,
      minSpeechDurationMs: 200,
      onStateChange: (state) => {
        setHandsFreeState(state);
      },
      onTranscript: (text) => {
        void streamTurnRef.current(text, { addUser: true });
      },
      onBargeIn: () => {
        stopAllSpeech();
        avatar3DRef.current?.reactBargeIn();
      },
      onAuthError: setVoiceAuthMessage,
      onError: () => {
        // Microphone access error or headless environment
      },
    });

    handsFreeControllerRef.current = controller;
    void controller.start().catch(() => {
      // Graceful fallback when microphone permission not granted or unsupported
    });

    return () => {
      controller.stop();
      if (handsFreeControllerRef.current === controller) {
        handsFreeControllerRef.current = null;
      }
    };
  }, [handsFreeMode, stopAllSpeech]);

  const send = useCallback(() => {
    const text = input.trim();
    if (!text || loading) return;
    clearChatDraft(draftId);
    setInput('');
    void streamTurn(text, { addUser: true });
  }, [input, loading, streamTurn, draftId]);

  // Re-run a queued message's turn once the core is reachable again. The user
  // message is already cached/pushed, so this must not add a second copy.
  const retryAwaitingReply = useCallback(() => {
    if (!awaitingReply || loading) return;
    const { text, clientMessageId } = awaitingReply;
    setAwaitingReply(null);
    void streamTurn(text, { clientMessageId, addUser: false });
  }, [awaitingReply, loading, streamTurn]);

  // -----------------------------------------------------------------------
  // Regenerate last assistant response
  // -----------------------------------------------------------------------
  const regenerate = useCallback(async () => {
    if (loading || messages.length < 2) return;

    let lastUserIdx = -1;
    for (let i = messages.length - 1; i >= 0; i--) {
      if (messages[i].role === 'user') {
        lastUserIdx = i;
        break;
      }
    }
    if (lastUserIdx < 0) return;

    const lastUserText = messages[lastUserIdx].parts;
    setMessages((m) => {
      const next = [...m];
      if (next[next.length - 1].role === 'model') next.pop();
      return next;
    });
    await streamTurn(lastUserText, { addUser: false });
  }, [loading, messages, streamTurn]);

  // -----------------------------------------------------------------------
  // Reactions (client-side only)
  // -----------------------------------------------------------------------
  const handleReaction = useCallback((messageIndex: number, emoji: string) => {
    setMessages((m) => {
      const next = [...m];
      const msg = { ...next[messageIndex] };
      const reactions = msg.reactions ? [...msg.reactions] : [];
      playReaction();
      const idx = reactions.indexOf(emoji);
      if (idx >= 0) {
        reactions.splice(idx, 1);
      } else {
        reactions.push(emoji);
      }
      msg.reactions = reactions;
      next[messageIndex] = msg;
      return next;
    });
  }, []);

  // -----------------------------------------------------------------------
  // Quick reply handler (fills input only, does NOT auto-send)
  // -----------------------------------------------------------------------
  const handleQuickReply = useCallback((text: string) => {
    setInput(text);
  }, []);

  // -----------------------------------------------------------------------
  // Executive Center
  // -----------------------------------------------------------------------
  // Opening the drawer mounts the graph/Crons tabs, so release the camera
  // stream first: the Vision HUD must not keep decoding alongside them.
  const openExecutiveDrawer = useCallback(() => {
    setIsVisionHUDOpen(false);
    setIsExecutiveDrawerOpen(true);
  }, []);

  // -----------------------------------------------------------------------
  // Scroll to message (for search and timeline)
  // -----------------------------------------------------------------------
  const scrollToMessage = useCallback((index: number) => {
    const container = document.querySelector('.overflow-y-auto');
    if (!container) return;
    const messages_divs = container.querySelectorAll('[class*="animate-fade-in"]');
    const target = messages_divs[index];
    if (target) {
      target.scrollIntoView({ behavior: 'smooth', block: 'center' });
      target.classList.add('ring-2', 'ring-potato-400', 'rounded-xl');
      setTimeout(() => {
        target.classList.remove('ring-2', 'ring-potato-400', 'rounded-xl');
      }, 2000);
    }
  }, []);

  // -----------------------------------------------------------------------
  // Latest assistant text for quick replies and voice hero
  // -----------------------------------------------------------------------
  const latestAssistantText = useMemo(() => {
    if (messages.length === 0) return '';
    for (let i = messages.length - 1; i >= 0; i--) {
      if (messages[i].role === 'model') {
        return messages[i].parts;
      }
    }
    return '';
  }, [messages]);

  // Route cards on the newest assistant row, shown under LiveCaptions in voice
  // mode (the voice view has no transcript).
  const latestAssistantCards = useMemo(() => {
    for (let i = messages.length - 1; i >= 0; i--) {
      if (messages[i].role === 'model') {
        // A row older than the current turn is history: showing its cards
        // while a send starts or after a failure reads as a stale flash.
        if (i < cardsTurnStart) return [];
        return messages[i].cards ?? [];
      }
    }
    return [];
  }, [messages, cardsTurnStart]);

  // Latest user text for voice mode exchange preview
  const lastUserMessage = useMemo(() => {
    for (let i = messages.length - 1; i >= 0; i--) {
      if (messages[i].role === 'user') return messages[i];
    }
    return null;
  }, [messages]);

  // Avatar expressions & talking mouth
  const voiceExpression = useExpression(latestAssistantText, streaming);
  const voiceMouthOpen = useTalkingMouth(streaming, latestChunkLength);

  // Common Header Content with Mode Switch & Responsive Overflow
  const headerContent = (
    <header
      role="toolbar"
      aria-label="Chat controls"
      className="relative flex items-center justify-between gap-1.5 px-2.5 sm:px-4 pt-[max(0.75rem,env(safe-area-inset-top,0.75rem))] pb-2 border-b border-[var(--card-border)]/50 min-w-0 bg-[var(--card-bg)]/85 backdrop-blur-md shrink-0 z-30"
    >
      {/* Left: Executive Center trigger & Entity badge */}
      <div className="flex items-center gap-1.5 min-w-0 shrink-0">
        <button
          type="button"
          onClick={openExecutiveDrawer}
          className="btn-ghost p-1.5 text-[var(--muted)] hover:text-potato-600 transition-colors shrink-0 text-base rounded-lg"
          title="Executive Center & Workflows"
          aria-label="Potaeto Executive Center"
          aria-expanded={isExecutiveDrawerOpen}
          aria-controls="potaeto-executive-drawer"
          data-testid="open-executive-drawer-btn"
        >
          ⚡
        </button>

        <div
          data-testid="entity-badge"
          className="inline-flex items-center gap-1 min-w-0 shrink-0 text-xs font-semibold text-[var(--foreground)] bg-[var(--card-border)]/20 px-2 py-1 rounded-full border border-[var(--card-border)]/40"
          title={`Chatting with ${entityName}`}
        >
          <span className="shrink-0 text-xs" aria-hidden>🥔</span>
          <span className="truncate max-w-[70px] min-[360px]:max-w-[90px] sm:max-w-[130px]">
            {entityName}
          </span>
        </div>
      </div>

      {/* Center: Mode Switch Toggle (🥔 Voice | 💬 Chat) */}
      <div
        role="group"
        aria-label="View mode toggle"
        data-testid="chat-mode-toggle"
        className="inline-flex items-center rounded-full bg-[var(--card-border)]/40 p-0.5 text-xs font-medium shrink-0 shadow-inner border border-[var(--card-border)]/30 mx-1"
      >
        <button
          type="button"
          onClick={() => handleToggleMode('voice')}
          className={`px-2 min-[380px]:px-2.5 py-1 rounded-full transition-all text-xs flex items-center gap-1 whitespace-nowrap ${
            viewMode === 'voice'
              ? 'bg-potato-500 text-white shadow-xs font-semibold'
              : 'text-[var(--muted)] hover:text-[var(--foreground)]'
          }`}
          aria-label="3D Voice Mode"
          aria-pressed={viewMode === 'voice'}
          title="Switch to Ambient 3D Voice Mode"
        >
          <span aria-hidden>🥔</span>
          <span>Voice</span>
        </button>
        <button
          type="button"
          onClick={() => handleToggleMode('classic')}
          className={`px-2 min-[380px]:px-2.5 py-1 rounded-full transition-all text-xs flex items-center gap-1 whitespace-nowrap ${
            viewMode === 'classic'
              ? 'bg-potato-500 text-white shadow-xs font-semibold'
              : 'text-[var(--muted)] hover:text-[var(--foreground)]'
          }`}
          aria-label="Classic Chat Mode"
          aria-pressed={viewMode === 'classic'}
          title="Switch to Classic Chat Bubble Mode"
        >
          <span aria-hidden>💬</span>
          <span>Chat</span>
        </button>
      </div>

      {/* Right: HandsFree Toggle + Overflow menu button */}
      <div className="flex items-center gap-1 shrink-0">
        <HandsFreeToggle enabled={handsFreeMode} onToggle={handleToggleHandsFree} />

        {/* More / Overflow Menu Button */}
        <button
          ref={overflowBtnRef}
          type="button"
          onClick={() => setIsOverflowOpen((prev) => !prev)}
          className={`p-1.5 rounded-lg text-sm text-[var(--muted)] hover:text-potato-600 transition-colors shrink-0 flex items-center justify-center border ${
            isOverflowOpen
              ? 'bg-potato-500/10 text-potato-600 border-potato-400/40'
              : 'border-transparent hover:bg-[var(--card-border)]/30'
          }`}
          aria-label="More options and settings"
          aria-expanded={isOverflowOpen}
          aria-haspopup="true"
          data-testid="header-overflow-btn"
          title="More settings and tools"
        >
          ⋯
        </button>
      </div>

      {/* Glassmorphic Overflow Popover Menu */}
      <div
        ref={overflowMenuRef}
        id="chat-header-overflow-menu"
        data-testid="header-overflow-menu"
        role="region"
        aria-label="Additional chat controls"
        className={`absolute right-2 sm:right-4 top-[calc(100%+0.5rem)] z-50 w-72 max-w-[calc(100vw-1rem)] max-h-[calc(100dvh-5.5rem)] space-y-3 overflow-y-auto overscroll-contain p-3 rounded-2xl bg-[var(--card)] sm:bg-[var(--card-bg)]/95 sm:backdrop-blur-xl border border-[var(--card-border)] shadow-2xl transition-all ${
          isOverflowOpen ? 'opacity-100 scale-100' : 'hidden pointer-events-none'
        }`}
      >
        {/* Intelligence & Voice Section */}
        <div className="space-y-1.5">
          <div className="text-[10px] font-bold uppercase tracking-wider text-[var(--muted)] px-1">
            Intelligence & Voice
          </div>
          <div className="flex flex-col gap-1.5">
            {/* Model Picker */}
            <div className="flex items-center justify-between gap-2 p-1.5 rounded-lg bg-[var(--card)] border border-[var(--card-border)]/50">
              <span className="text-xs text-[var(--muted)] flex items-center gap-1.5 shrink-0">
                <span aria-hidden>🤖</span>
                <span>Model</span>
              </span>
              <ModelPicker />
            </div>

            {/* Voice Persona & Studio */}
            <div className="flex items-center justify-between gap-2 p-1.5 rounded-lg bg-[var(--card)] border border-[var(--card-border)]/50">
              <span className="text-xs text-[var(--muted)] flex items-center gap-1.5 shrink-0">
                <span aria-hidden>🎙️</span>
                <span>Voice</span>
              </span>
              <VoicePersonaPicker
                selectedVoice={selectedVoice}
                onSelectVoice={handleSelectVoice}
                onOpenStudio={() => {
                  setIsVoiceStudioOpen(true);
                  setIsOverflowOpen(false);
                }}
              />
            </div>

            {/* Server Connection */}
            <div className="flex items-center justify-between gap-2 p-1.5 rounded-lg bg-[var(--card)] border border-[var(--card-border)]/50">
              <span className="text-xs text-[var(--muted)] flex items-center gap-1.5 shrink-0">
                <span aria-hidden>🌐</span>
                <span>Server</span>
              </span>
              <ServerConnectionButton
                onOpenSettings={() => {
                  setIsServerSettingsOpen(true);
                  setIsOverflowOpen(false);
                }}
              />
            </div>
          </div>
        </div>

        {/* Chat Tools Section */}
        <div className="space-y-1.5 pt-1.5 border-t border-[var(--card-border)]/50">
          <div className="text-[10px] font-bold uppercase tracking-wider text-[var(--muted)] px-1">
            Chat Tools
          </div>
          <div className="flex items-center justify-between gap-2 px-1">
            <div className="flex items-center gap-1">
              <ChatSearch
                messages={messages}
                onScrollToMessage={(i) => {
                  scrollToMessage(i);
                  setIsOverflowOpen(false);
                }}
              />
              <ChatExport messages={messages} entityName={entityName} />
            </div>
            <div className="flex items-center gap-1.5">
              <span className="text-[11px] text-[var(--muted)]">Sound:</span>
              <SoundToggle />
            </div>
          </div>
        </div>

        {/* System Navigation Section */}
        <div className="space-y-1.5 pt-1.5 border-t border-[var(--card-border)]/50">
          <div className="text-[10px] font-bold uppercase tracking-wider text-[var(--muted)] px-1">
            System Navigation
          </div>
          <div className="grid grid-cols-2 gap-1.5">
            <Link
              href="/memory"
              onClick={() => setIsOverflowOpen(false)}
              className="flex items-center gap-1.5 px-2.5 py-1.5 text-xs text-[var(--foreground)] bg-[var(--card)] hover:bg-potato-50 dark:hover:bg-potato-950/30 rounded-lg border border-[var(--card-border)]/60 transition-colors"
              title="Memory governance"
            >
              <span aria-hidden>🧠</span>
              <span className="truncate">Memory</span>
            </Link>
            <Link
              href="/hardware"
              onClick={() => setIsOverflowOpen(false)}
              className="flex items-center gap-1.5 px-2.5 py-1.5 text-xs text-[var(--foreground)] bg-[var(--card)] hover:bg-potato-50 dark:hover:bg-potato-950/30 rounded-lg border border-[var(--card-border)]/60 transition-colors"
              title="Hardware & Sensors"
            >
              <span aria-hidden>🔌</span>
              <span className="truncate">Hardware</span>
            </Link>
            <Link
              href="/library"
              onClick={() => setIsOverflowOpen(false)}
              className="col-span-2 flex items-center gap-1.5 px-2.5 py-1.5 text-xs text-[var(--foreground)] bg-[var(--card)] hover:bg-potato-50 dark:hover:bg-potato-950/30 rounded-lg border border-[var(--card-border)]/60 transition-colors"
              title="Audiobooks"
            >
              <span aria-hidden>🎧</span>
              <span className="truncate">Audiobooks</span>
            </Link>
            <Link
              href="/papers"
              onClick={() => setIsOverflowOpen(false)}
              className="col-span-2 flex items-center gap-1.5 px-2.5 py-1.5 text-xs text-[var(--foreground)] bg-[var(--card)] hover:bg-potato-50 dark:hover:bg-potato-950/30 rounded-lg border border-[var(--card-border)]/60 transition-colors"
              title="Research Papers — adaptive interactive explainers"
            >
              <span aria-hidden>📄</span>
              <span className="truncate">Papers — research explainers</span>
            </Link>
            <Link
              href="/notes"
              onClick={() => setIsOverflowOpen(false)}
              className="flex items-center gap-1.5 px-2.5 py-1.5 text-xs text-[var(--foreground)] bg-[var(--card)] hover:bg-potato-50 dark:hover:bg-potato-950/30 rounded-lg border border-[var(--card-border)]/60 transition-colors"
              title="Notes — verbatim capture"
            >
              <span aria-hidden>📝</span>
              <span className="truncate">Notes</span>
            </Link>
            <Link
              href="/polestar"
              onClick={() => setIsOverflowOpen(false)}
              className="flex items-center gap-1.5 px-2.5 py-1.5 text-xs text-[var(--foreground)] bg-[var(--card)] hover:bg-potato-50 dark:hover:bg-potato-950/30 rounded-lg border border-[var(--card-border)]/60 transition-colors"
              title="Polestar — life goals"
            >
              <span aria-hidden>⭐</span>
              <span className="truncate">Polestar</span>
            </Link>
            <Link
              href="/movement"
              onClick={() => setIsOverflowOpen(false)}
              className="flex items-center gap-1.5 px-2.5 py-1.5 text-xs text-[var(--foreground)] bg-[var(--card)] hover:bg-potato-50 dark:hover:bg-potato-950/30 rounded-lg border border-[var(--card-border)]/60 transition-colors"
              title="Movement — private activity archive"
            >
              <span aria-hidden>🚶</span>
              <span className="truncate">Movement</span>
            </Link>
            <Link
              href="/journal"
              onClick={() => setIsOverflowOpen(false)}
              className="flex items-center gap-1.5 px-2.5 py-1.5 text-xs text-[var(--foreground)] bg-[var(--card)] hover:bg-potato-50 dark:hover:bg-potato-950/30 rounded-lg border border-[var(--card-border)]/60 transition-colors"
              title="Journal — private daily journal"
            >
              <span aria-hidden>📓</span>
              <span className="truncate">Journal</span>
            </Link>
            <Link
              href="/wearables"
              onClick={() => setIsOverflowOpen(false)}
              className="flex items-center gap-1.5 px-2.5 py-1.5 text-xs text-[var(--foreground)] bg-[var(--card)] hover:bg-potato-50 dark:hover:bg-potato-950/30 rounded-lg border border-[var(--card-border)]/60 transition-colors"
              title="Wearables — watch sensors & prompts"
            >
              <span aria-hidden>⌚</span>
              <span className="truncate">Wearables</span>
            </Link>
          </div>
        </div>
      </div>
    </header>
  );

  return (
    <>
      {(voiceAuthMessage || approvalStatus) && (
        <div className="fixed left-1/2 top-2 z-50 flex w-[min(92vw,32rem)] -translate-x-1/2 flex-col gap-2">
          {voiceAuthMessage && (
            <div
              role="alert"
              className="flex items-center justify-between gap-3 rounded-xl border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-700 shadow dark:text-amber-300"
            >
              <span>{voiceAuthMessage}</span>
              <button
                type="button"
                className="ml-3 shrink-0 font-semibold"
                onClick={() => setVoiceAuthMessage(null)}
              >
                Dismiss
              </button>
            </div>
          )}
          {approvalStatus && (
            <div
              role="status"
              data-testid="approval-status"
              className="flex items-center justify-between gap-3 rounded-xl border border-[var(--card-border)] bg-[var(--card)] px-3 py-2 text-xs text-[var(--foreground)] shadow"
            >
              <span>{approvalStatus}</span>
              <button
                type="button"
                className="ml-3 shrink-0 font-semibold"
                onClick={() => setApprovalStatus(null)}
              >
                Dismiss
              </button>
            </div>
          )}
        </div>
      )}
      {viewMode === 'voice' ? (
        <div className="flex-1 flex flex-col h-[100dvh] max-h-[100dvh] overflow-hidden relative select-none bg-gradient-to-b from-[var(--background)] via-[var(--background)] to-[var(--card-bg)]/40">
          {/* Header */}
          {headerContent}

          {/* Voice-First Hero Stage */}
          <div className="flex-1 flex flex-col items-center justify-between px-3 sm:px-6 py-2 overflow-hidden relative w-full max-w-lg mx-auto">
            {/* Offline Awaiting Reply Banner */}
            {awaitingReply && (
              <div
                role="status"
                className="w-full mx-auto mb-2 flex items-center justify-between gap-3 rounded-xl bg-amber-500/10 border border-amber-500/30 px-3.5 py-2 text-xs text-amber-700 dark:text-amber-300 shrink-0"
              >
                <span>
                  {online
                    ? 'Sent — awaiting reply.'
                    : 'Saved offline — will send when you reconnect.'}
                </span>
                <button
                  type="button"
                  onClick={retryAwaitingReply}
                  disabled={loading}
                  className="btn-ghost shrink-0 px-2 py-1 text-xs font-semibold"
                >
                  Retry
                </button>
              </div>
            )}

            {/* 3D Potato Hero Avatar */}
            <div className="w-full flex-1 flex flex-col items-center justify-center relative min-h-[140px] max-h-[220px] my-auto bg-[radial-gradient(circle_at_50%_50%,_rgba(245,158,11,0.08)_0%,_transparent_70%)]">
              <Potato3DCanvas
                ref={avatar3DRef}
                expression={voiceExpression.state}
                mouthOpenOverride={voiceMouthOpen}
                isTalking={streaming || isSpeaking}
                targetGaze={mascot3DGazeTarget}
                height={220}
                className="w-full max-w-xs drop-shadow-xl"
              />
            </div>

            {/* Floating Live Captions */}
            <div className="w-full px-1 mb-2 shrink-0 z-10">
              <LiveCaptions
                text={latestAssistantText || (streaming ? '...' : '')}
                isStreaming={streaming}
                isSpeaking={isSpeaking}
                duplexMode={true}
                onOpenChat={() => handleToggleMode('classic')}
              />
              {latestAssistantCards.length > 0 && (
                <div className="mt-2 space-y-1.5" data-testid="voice-route-cards">
                  {latestAssistantCards.map((card) =>
                    card.type === 'paper_explainer' ? (
                      <PaperChatCard
                        key={`paper_explainer:${card.paperId}:${card.explainerId}`}
                        card={card}
                        compact
                      />
                    ) : (
                      <MovementRouteCard
                        key={`${card.type}:${card.activityId}`}
                        card={card}
                        compact
                      />
                    ),
                  )}
                </div>
              )}
              {speechEngine && (
                <div
                  role="status"
                  aria-live="polite"
                  className="mt-1 text-center text-[10px] uppercase tracking-[0.15em] text-[var(--muted)]/80"
                >
                  Voice: {describeTtsEngine(speechEngine)}
                </div>
              )}
            </div>

            {/* Recent User Prompt Chip */}
            {lastUserMessage && (
              <div className="w-full max-w-md px-3 text-center my-0.5 shrink-0">
                <span className="inline-block text-xs text-[var(--muted)] truncate max-w-xs bg-[var(--card-bg)]/70 px-3 py-1 rounded-full border border-[var(--card-border)]/50">
                  <strong className="text-potato-600 dark:text-potato-400 mr-1.5">You:</strong>
                  {lastUserMessage.parts}
                </span>
              </div>
            )}

            {/* Glowing Ambient Microphone Orb */}
            <div className="my-1.5 shrink-0 flex flex-col items-center justify-center">
              <VoiceAmbientOrb
                onTranscript={(text) => {
                  void streamTurn(text, { addUser: true });
                }}
                disabled={loading}
                isSpeaking={isSpeaking}
                duplexMode={true}
                handsFree={handsFreeMode}
                handsFreeState={handsFreeState}
                onToggleHandsFree={handleToggleHandsFree}
                onInterrupt={() => {
                  avatar3DRef.current?.reactBargeIn();
                  stopAllSpeech();
                  handsFreeControllerRef.current?.interrupt();
                }}
              />
            </div>

            {/* Bottom Keyboard Text Input Bar */}
            <div className="w-full max-w-md mx-auto pt-1 pb-[max(1.5rem,env(safe-area-inset-bottom,1.5rem))] shrink-0">
              <form
                onSubmit={(e) => {
                  e.preventDefault();
                  send();
                }}
                className="flex items-center gap-2 p-1.5 rounded-full bg-[var(--card-bg)]/80 backdrop-blur-md border border-[var(--card-border)] shadow-xs focus-within:ring-2 focus-within:ring-potato-400/50"
              >
                <input
                  type="text"
                  value={input}
                  onChange={(e) => setInput(e.target.value)}
                  placeholder={`Message ${entityName}...`}
                  disabled={loading}
                  className="flex-1 px-4 py-1.5 bg-transparent text-sm outline-none text-[var(--foreground)] placeholder:text-[var(--muted)]"
                />
                <button
                  type="button"
                  onClick={() => setIsVisionHUDOpen((prev) => !prev)}
                  title="Toggle Vision HUD"
                  aria-label="Toggle Vision HUD"
                  className="p-1.5 rounded-full text-[var(--muted)] hover:text-potato-500 hover:bg-potato-500/10 transition-colors flex items-center justify-center shrink-0"
                >
                  <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                    <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M3 9a2 2 0 012-2h.93a2 2 0 001.664-.89l.812-1.22A2 2 0 0110.07 4h3.86a2 2 0 011.664.89l.812 1.22A2 2 0 0018.07 7H19a2 2 0 012 2v9a2 2 0 01-2 2H5a2 2 0 01-2-2V9z" />
                    <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M15 13a3 3 0 11-6 0 3 3 0 016 0z" />
                  </svg>
                </button>
                <button
                  type="submit"
                  disabled={loading || !input.trim()}
                  name="Send"
                  aria-label="Send"
                  className="btn-primary rounded-full px-4 py-1.5 text-xs font-semibold disabled:opacity-40"
                >
                  Send
                </button>
              </form>
            </div>
          </div>
        </div>
      ) : (
        <div className="flex-1 flex flex-col h-[100dvh] max-h-[100dvh] overflow-hidden relative">
          <ChatBase
            messages={messages}
            entityName={entityName}
            avatarTemplate={avatarTemplate}
            conversationId={conversationId ?? entityId}
            loading={loading}
            streaming={streaming}
            initialLoading={initialLoading}
            latestChunkLength={latestChunkLength}
            input={input}
            onInputChange={setInput}
            onSend={send}
            inputDisabled={Boolean(activeApproval)}
            onReaction={handleReaction}
            onRegenerate={regenerate}
            onSpeak={(text) => { void speechPlayer.speak(text, { voice: selectedVoice }); }}
            headerContent={headerContent}
            handsFreeActive={handsFreeMode}
            onPauseHandsFree={handleToggleHandsFree}
            onSwitchToVoiceMode={() => handleToggleMode('voice')}
            onToggleVision={() => setIsVisionHUDOpen((prev) => !prev)}
            hudPosition={hudScreenPosition}
            aboveMessages={
              <MoodTimeline messages={messages} onClickMessage={scrollToMessage} />
            }
            aboveInput={
              <>
                {awaitingReply && (
                  <div
                    role="status"
                    className="mx-4 mb-2 flex items-center justify-between gap-3 rounded-lg bg-amber-100 dark:bg-amber-900/30 px-3 py-2 text-sm text-amber-800 dark:text-amber-200"
                  >
                    <span>
                      {online
                        ? 'Sent — awaiting reply.'
                        : 'Saved offline — will send when you reconnect.'}
                    </span>
                    <button
                      type="button"
                      onClick={retryAwaitingReply}
                      disabled={loading}
                      className="btn-ghost shrink-0 px-2 py-1 text-xs"
                    >
                      Retry
                    </button>
                  </div>
                )}
                {!loading && latestAssistantText ? (
                  <QuickReplies
                    latestAssistantText={latestAssistantText}
                    onSelect={handleQuickReply}
                    disabled={loading}
                  />
                ) : null}
              </>
            }
          />
        </div>
      )}

      {activeApproval && (
        <ApprovalModal
          approval={activeApproval}
          loading={approvalLoading}
          onResolve={handleResolveApproval}
          onDismiss={handleDismissApproval}
        />
      )}

      <VisionCompanionHUD
        isOpen={isVisionHUDOpen}
        onClose={() => setIsVisionHUDOpen(false)}
        onPositionChange={setHudScreenPosition}
        onAnalyze={handleVisionAnalyze}
        coreBaseUrl={client?.getBaseUrl ? client.getBaseUrl() : resolveCoreBaseUrl()}
      />

      <TaskWorkflowDrawer
        isOpen={isExecutiveDrawerOpen}
        onClose={() => setIsExecutiveDrawerOpen(false)}
      />

      <VoiceStudioModal
        isOpen={isVoiceStudioOpen}
        onClose={() => setIsVoiceStudioOpen(false)}
        selectedVoice={selectedVoice}
        onSelectVoice={handleSelectVoice}
        speechSpeed={speechSpeed}
        onSpeedChange={handleSpeedChange}
      />

      <ServerConnectionModal
        isOpen={isServerSettingsOpen}
        onClose={() => setIsServerSettingsOpen(false)}
      />
    </>
  );
}
