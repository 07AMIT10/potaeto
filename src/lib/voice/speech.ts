/**
 * Resilient multi-tier speech synthesis for Web, Tauri Desktop, and Android WebView.
 *
 * Tier 1: Browser/WebView native Web Speech API (`window.speechSynthesis`).
 * Tier 2: Core server-side fallback (`/v1/voice/synthesize` returning 24kHz/16kHz WAV audio stream).
 *
 * Includes:
 * - Clause 0 First-Sentence Priority Splitter for sub-second Time-To-First-Audio (TTFA).
 * - Streaming sentence prefetch & FIFO audio playback queue pipeline.
 * - Sub-10ms barge-in and cancellation support.
 */

import { resolveCoreBaseUrl } from '@/lib/core/config';
import { surfaceVoiceAuthError, voiceRequestInit } from './auth';

export interface SpeechOptions {
  voice?: string;
  rate?: number;
  pitch?: number;
  volume?: number;
  coreBaseUrl?: string;
  authToken?: string;
  /** Called once with a re-pair message when a voice route returns 401. */
  onAuthError?: (message: string) => void;
}

export interface SpeechStream {
  push(chunk: string): void;
  end(): Promise<boolean>;
  stop(): void;
}

/**
 * Emoji, pictographs, dingbats, arrows, and other visual-only glyphs. Speech
 * engines either drop them or read their Unicode names aloud. Ordinary
 * punctuation (`.,;:!?'"-()%`) is deliberately preserved.
 */
const NON_SPEECH_SYMBOLS =
  /[\u{1F000}-\u{1FAFF}\u{2190}-\u{21FF}\u{2300}-\u{23FF}\u{2500}-\u{257F}\u{25A0}-\u{25FF}\u{2600}-\u{27BF}\u{2B00}-\u{2BFF}\u{200B}-\u{200F}\u{20E3}\u{FE00}-\u{FE0F}\u{FEFF}]/gu;

/**
 * Clean markdown symbols, headers, bullet points, memory citations, and tags
 * so speech synthesizers speak natural conversational dialogue.
 */
export function cleanSpeechText(raw: string): string {
  if (!raw) return '';
  return raw
    // Strip reasoning tags e.g. <think>...</think>
    .replace(/<think>[\s\S]*?<\/think>/gi, '')
    // Strip emojis/pictographs and other visual-only symbols
    .replace(NON_SPEECH_SYMBOLS, '')
    // Strip markdown links [label](url) -> label
    .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
    // Strip bracketed memory citations & system tags like [potaeto-oss-repository-live-2026-11-13] or [tag-1]
    .replace(/\[[a-zA-Z0-9_\-\.]+\]/g, '')
    // Remove code blocks
    .replace(/```[\s\S]*?```/g, '')
    .replace(/`([^`]+)`/g, '$1')
    // Remove markdown formatting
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
    // Drop the space an emoji leaves in front of punctuation ("done 👍.")
    .replace(/\s+([.,!?;:])/g, '$1')
    // Normalize spaces and line breaks to smooth dialogue
    .replace(/\s+/g, ' ')
    .trim();
}

/**
 * Maximum words per synthesis unit. Long clauses are cut at a comma or word
 * boundary so the first audio arrives sooner instead of after one huge request.
 */
export const MAX_SYNTH_WORDS = 18;

/** Fragments shorter than this fold into the previous unit when under the cap. */
export const MIN_SYNTH_WORDS = 3;

const CLAUSE_END_RE = /[,;:—\-]+$/;
const SENTENCE_END_RE = /[.?!]["')\]]?$/;

function wordTokens(text: string): RegExpMatchArray[] {
  return Array.from(text.matchAll(/\S+/g));
}

/** Split one capped unit off the front of `text`, preferring a clause boundary. */
function cappedPrefix(
  text: string,
  maxWords: number = MAX_SYNTH_WORDS
): { unit: string; rest: string } {
  const stripped = text.trim();
  const tokens = wordTokens(stripped);
  if (tokens.length <= maxWords) {
    return { unit: stripped, rest: '' };
  }
  const window = tokens.slice(0, maxWords);
  let cut = window.length;
  for (let i = window.length - 1; i > 0; i--) {
    if (CLAUSE_END_RE.test(window[i][0])) {
      cut = i + 1;
      break;
    }
  }
  const last = window[cut - 1];
  const end = (last.index ?? 0) + last[0].length;
  return { unit: stripped.slice(0, end).trim(), rest: stripped.slice(end).trim() };
}

/** Split text into units of at most `maxWords`, preserving punctuation. */
export function splitCappedUnits(text: string, maxWords: number = MAX_SYNTH_WORDS): string[] {
  const units: string[] = [];
  let rest = text.trim();
  while (rest) {
    const { unit, rest: remainder } = cappedPrefix(rest, maxWords);
    if (unit) units.push(unit);
    if (!remainder || remainder === rest) break;
    rest = remainder;
  }
  return units.filter(Boolean);
}

/** Fold short fragments into the previous unit when the cap allows.
 *
 * Complete short sentences (ending in `.?!`) are left alone: merging them
 * would combine two utterances and distort their prosody.
 */
export function mergeShortUnits(
  units: string[],
  maxWords: number = MAX_SYNTH_WORDS,
  minWords: number = MIN_SYNTH_WORDS
): string[] {
  const merged: string[] = [];
  for (const unit of units) {
    const unitWords = unit.split(/\s+/).filter(Boolean).length;
    const previous = merged[merged.length - 1];
    if (
      previous &&
      unitWords < minWords &&
      !SENTENCE_END_RE.test(unit) &&
      previous.split(/\s+/).filter(Boolean).length + unitWords <= maxWords
    ) {
      merged[merged.length - 1] = `${previous} ${unit}`;
    } else {
      merged.push(unit);
    }
  }
  return merged;
}

/**
 * Incremental sentence splitter with Clause 0 First-Sentence Priority.
 * Splits early on clause boundaries for the very first phrase (TTFA < 1s),
 * then switches to full sentence boundaries for natural prosody.
 */
export class ClientSentenceSplitter {
  private buffer = '';
  private clause0Emitted = false;
  private clause0MinWords: number;
  private insideThinkTag = false;

  constructor(clause0MinWords = 5) {
    this.clause0MinWords = clause0MinWords;
  }

  /**
   * Emit one capped unit when more than the cap is buffered. Only fires once
   * the buffer ends on a word or clause boundary so a streaming token is not
   * cut in half.
   */
  private drainCapped(): string[] {
    if (!this.buffer) return [];
    const words = this.buffer.split(/\s+/).filter(Boolean);
    if (words.length <= MAX_SYNTH_WORDS) return [];
    const tail = this.buffer.slice(-1);
    if (!(/\s/.test(tail) || '.?!,;:—-'.includes(tail))) return [];
    const { unit, rest } = cappedPrefix(this.buffer);
    if (!unit) return [];
    this.buffer = rest;
    return [unit];
  }

  push(chunk: string): string[] {
    if (!chunk) return [];

    // Filter <think>...</think> tags incrementally
    let cleanChunk = '';
    for (let i = 0; i < chunk.length; i++) {
      if (!this.insideThinkTag) {
        if (chunk.slice(i, i + 7).toLowerCase() === '<think>') {
          this.insideThinkTag = true;
          i += 6;
          continue;
        }
        cleanChunk += chunk[i];
      } else {
        if (chunk.slice(i, i + 8).toLowerCase() === '</think>') {
          this.insideThinkTag = false;
          i += 7;
          continue;
        }
      }
    }

    if (!cleanChunk) return [];
    this.buffer += cleanChunk;
    const sentences: string[] = [];
    let startIdx = 0;

    while (startIdx < this.buffer.length) {
      if (!this.clause0Emitted) {
        const slice = this.buffer.slice(startIdx);
        const match = slice.match(/(?:([.?!]+)(?:\s+|$)|([,;:\-—]+)(?:\s+|$)|([\r\n]+))/);
        if (!match || match.index === undefined) {
          const capped = this.drainCapped();
          if (capped.length) {
            sentences.push(...capped);
            this.clause0Emitted = true;
            continue;
          }
          break;
        }

        const term = match[1] || match[2] || match[3];
        const matchStart = startIdx + match.index;
        const matchEnd = matchStart + match[0].length;
        const candidate = this.buffer.slice(0, matchStart + term.length).trim();
        const rest = this.buffer.slice(matchEnd);

        // Check abbreviations (Dr., Mr., etc.)
        if (match[1] && match[1].includes('.')) {
          if (/\b(Mr|Mrs|Ms|Dr|Prof|Sr|Jr|vs|etc|e\.g|i\.e)\.$/i.test(candidate)) {
            startIdx = matchEnd;
            continue;
          }
          if (/\d+\.$/.test(candidate) && /^\d+/.test(rest)) {
            startIdx = matchEnd;
            continue;
          }
        }

        // Clause boundary punctuation (comma, semicolon, dash, colon)
        if (match[2]) {
          const words = candidate.split(/\s+/).filter(Boolean);
          if (words.length < this.clause0MinWords) {
            startIdx = matchEnd;
            continue;
          }
        }

        const cleaned = cleanSpeechText(candidate);
        const units = splitCappedUnits(cleaned);
        if (units.length) {
          sentences.push(...units);
          this.clause0Emitted = true;
        }
        this.buffer = rest;
        startIdx = 0;
      } else {
        // Subsequent sentences: match (.?!) or newlines
        const slice = this.buffer.slice(startIdx);
        const match = slice.match(/(?:([.?!]+)(?:\s+|$)|([\r\n]+))/);
        if (!match || match.index === undefined) {
          // Fallback: if buffer is getting long (> 15 words) with a comma, split
          const commaMatch = slice.match(/([,;:\-—]+)(?:\s+|$)/);
          if (commaMatch && commaMatch.index !== undefined) {
            const matchStart = startIdx + commaMatch.index;
            const matchEnd = matchStart + commaMatch[0].length;
            const candidate = this.buffer.slice(0, matchStart + commaMatch[1].length).trim();
            const words = candidate.split(/\s+/).filter(Boolean);
            if (words.length >= 15) {
              const cleaned = cleanSpeechText(candidate);
              const units = splitCappedUnits(cleaned);
              if (units.length) {
                sentences.push(...units);
              }
              this.buffer = this.buffer.slice(matchEnd);
              startIdx = 0;
              continue;
            }
          }
          const capped = this.drainCapped();
          if (capped.length) {
            sentences.push(...capped);
            continue;
          }
          break;
        }

        const term = match[1] || match[2];
        const matchStart = startIdx + match.index;
        const matchEnd = matchStart + match[0].length;
        const candidate = this.buffer.slice(0, matchStart + term.length).trim();
        const rest = this.buffer.slice(matchEnd);

        if (match[1] && match[1].includes('.')) {
          if (/\b(Mr|Mrs|Ms|Dr|Prof|Sr|Jr|vs|etc|e\.g|i\.e)\.$/i.test(candidate)) {
            startIdx = matchEnd;
            continue;
          }
          if (/\d+\.$/.test(candidate) && /^\d+/.test(rest)) {
            startIdx = matchEnd;
            continue;
          }
        }

        const cleaned = cleanSpeechText(candidate);
        const units = splitCappedUnits(cleaned);
        if (units.length) {
          sentences.push(...units);
        }
        this.buffer = rest;
        startIdx = 0;
      }
    }

    return mergeShortUnits(sentences);
  }

  flush(): string[] {
    const rem = cleanSpeechText(this.buffer);
    this.buffer = '';
    this.clause0Emitted = false;
    this.insideThinkTag = false;
    if (rem) {
      return mergeShortUnits(splitCappedUnits(rem));
    }
    return [];
  }

  reset(): void {
    this.buffer = '';
    this.clause0Emitted = false;
    this.insideThinkTag = false;
  }
}

interface AudioQueueItem {
  text: string;
  fetchPromise: Promise<{ audio: HTMLAudioElement; objectUrl: string } | null>;
}

export class SpeechPlayer {
  private activeAudio: HTMLAudioElement | null = null;
  private speaking = false;
  private playId = 0;
  private activeAbortController: AbortController | null = null;

  isSpeaking(): boolean {
    if (typeof window !== 'undefined' && 'speechSynthesis' in window) {
      if (window.speechSynthesis.speaking) return true;
    }
    return this.speaking;
  }

  stop(): void {
    this.playId++;
    if (this.activeAbortController) {
      try {
        this.activeAbortController.abort();
      } catch {
        // Ignore abort error
      }
      this.activeAbortController = null;
    }
    if (typeof window !== 'undefined' && 'speechSynthesis' in window) {
      try {
        window.speechSynthesis.cancel();
      } catch {
        // Ignore error on cancel
      }
    }
    if (this.activeAudio) {
      try {
        this.activeAudio.pause();
        this.activeAudio.src = '';
      } catch {
        // Ignore error on audio pause
      }
      this.activeAudio = null;
    }
    this.speaking = false;
  }

  /**
   * Start a streaming speech session. Tokens or sentence chunks can be pushed incrementally.
   * Sentences are synthesized in the background concurrently and played in strict FIFO order.
   */
  startStream(options: SpeechOptions = {}): SpeechStream {
    this.stop();
    const streamId = ++this.playId;
    const abortController = new AbortController();
    this.activeAbortController = abortController;

    const splitter = new ClientSentenceSplitter();
    const queue: AudioQueueItem[] = [];
    let streamEnded = false;
    let isProcessing = false;
    let authFailed = false;
    let notifyQueueUpdate: (() => void) | null = null;

    let streamResolve: (val: boolean) => void;
    const completionPromise = new Promise<boolean>((resolve) => {
      streamResolve = resolve;
    });

    const prefetchSentence = async (
      text: string
    ): Promise<{ audio: HTMLAudioElement; objectUrl: string } | null> => {
      if (this.playId !== streamId || typeof window === 'undefined' || typeof Audio === 'undefined') {
        return null;
      }

      const baseUrl = resolveCoreBaseUrl(options.coreBaseUrl);
      const url = `${baseUrl}/v1/voice/synthesize`;

      try {
        const res = await fetch(
          url,
          voiceRequestInit(
            {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                text,
                voice: options.voice || 'kokoro:af_bella+af_heart',
                speed: options.rate || 1.0,
                parallel: true,
              }),
              signal: abortController.signal,
            },
            options.authToken
          )
        );

        if (res.status === 401) {
          const alreadyFailed = authFailed;
          authFailed = true;
          if (!alreadyFailed) surfaceVoiceAuthError(options.onAuthError);
          return null;
        }

        if (!res.ok || this.playId !== streamId) {
          return null;
        }

        const blob = await res.blob();
        if (this.playId !== streamId) return null;

        const objectUrl = URL.createObjectURL(blob);
        const audio = new Audio(objectUrl);
        return { audio, objectUrl };
      } catch {
        return null;
      }
    };

    const processQueue = async (): Promise<void> => {
      if (isProcessing) return;
      isProcessing = true;

      try {
        while (this.playId === streamId && !authFailed) {
          if (queue.length === 0) {
            if (streamEnded) {
              break;
            }
            await new Promise<void>((resolve) => {
              notifyQueueUpdate = resolve;
            });
            continue;
          }

          const item = queue.shift()!;
          this.speaking = true;

          const audioResult = await item.fetchPromise;
          if (this.playId !== streamId) {
            if (audioResult) {
              URL.revokeObjectURL(audioResult.objectUrl);
            }
            break;
          }

          // A 401 means this device must re-pair; never substitute device TTS.
          if (authFailed) break;

          if (!audioResult) {
            // Fallback to Web Speech API for this sentence if server audio fetch failed
            await this.tryWebSpeech(item.text, options, streamId);
            continue;
          }

          const { audio, objectUrl } = audioResult;
          this.activeAudio = audio;

          await new Promise<void>((resolve) => {
            let done = false;
            const cleanup = () => {
              if (!done) {
                done = true;
                URL.revokeObjectURL(objectUrl);
                if (this.activeAudio === audio) {
                  this.activeAudio = null;
                }
                resolve();
              }
            };

            audio.onended = cleanup;
            audio.onerror = cleanup;
            audio.play().catch(cleanup);
          });
        }
      } finally {
        isProcessing = false;
        if (this.playId === streamId) {
          this.speaking = false;
          streamResolve(true);
        } else {
          streamResolve(false);
        }
      }
    };

    const enqueue = (sentence: string) => {
      if (this.playId !== streamId || !sentence || authFailed) return;
      const fetchPromise = prefetchSentence(sentence);
      queue.push({ text: sentence, fetchPromise });
      if (notifyQueueUpdate) {
        const cb = notifyQueueUpdate;
        notifyQueueUpdate = null;
        cb();
      } else {
        void processQueue();
      }
    };

    return {
      push: (chunk: string) => {
        if (this.playId !== streamId) return;
        const sentences = splitter.push(chunk);
        for (const s of sentences) {
          enqueue(s);
        }
      },
      end: async (): Promise<boolean> => {
        if (this.playId !== streamId) return false;
        const flushed = splitter.flush();
        for (const s of flushed) {
          enqueue(s);
        }
        streamEnded = true;
        if (authFailed) {
          this.speaking = false;
          return true;
        }
        if (queue.length === 0 && !isProcessing) {
          this.speaking = false;
          return true;
        }
        if (notifyQueueUpdate) {
          const cb = notifyQueueUpdate;
          notifyQueueUpdate = null;
          cb();
        } else {
          void processQueue();
        }
        return completionPromise;
      },
      stop: () => {
        if (this.playId === streamId) {
          this.stop();
          streamResolve(false);
        }
      },
    };
  }

  async speak(rawText: string, options: SpeechOptions = {}): Promise<boolean> {
    const text = cleanSpeechText(rawText);
    if (!text) return false;
    this.stop();
    const currentId = this.playId;
    this.speaking = true;

    // Try Tier 1: Web Speech API (unless Tauri or non-speech environment)
    const webSpeechSuccess = await this.tryWebSpeech(text, options, currentId);
    if (this.playId !== currentId) {
      this.speaking = false;
      return false;
    }
    if (webSpeechSuccess) {
      this.speaking = false;
      return true;
    }

    // Try Tier 2: Core Server Fallback
    try {
      const coreSuccess = await this.playServerAudio(text, options, currentId);
      if (this.playId !== currentId) return false;
      return coreSuccess;
    } finally {
      if (this.playId === currentId) {
        this.speaking = false;
      }
    }
  }

  private tryWebSpeech(text: string, options: SpeechOptions, currentId: number): Promise<boolean> {
    return new Promise((resolve) => {
      // In Tauri or non-speech environments, bypass Web Speech API immediately
      if (
        this.playId !== currentId ||
        typeof window === 'undefined' ||
        !('speechSynthesis' in window) ||
        typeof SpeechSynthesisUtterance === 'undefined' ||
        window.location.origin.includes('tauri.localhost') ||
        window.location.origin.includes('tauri://')
      ) {
        resolve(false);
        return;
      }

      try {
        const utterance = new SpeechSynthesisUtterance(text);
        utterance.rate = options.rate ?? 1.0;
        utterance.pitch = options.pitch ?? 1.0;
        utterance.volume = options.volume ?? 1.0;

        let resolved = false;
        const timeout = setTimeout(() => {
          if (!resolved) {
            resolved = true;
            try {
              window.speechSynthesis.cancel();
            } catch {
              // ignore
            }
            resolve(false);
          }
        }, 15000);

        utterance.onend = () => {
          if (!resolved) {
            resolved = true;
            clearTimeout(timeout);
            resolve(this.playId === currentId);
          }
        };

        utterance.onerror = () => {
          if (!resolved) {
            resolved = true;
            clearTimeout(timeout);
            resolve(false);
          }
        };

        window.speechSynthesis.speak(utterance);
      } catch {
        resolve(false);
      }
    });
  }

  private async playServerAudio(text: string, options: SpeechOptions, currentId: number): Promise<boolean> {
    if (this.playId !== currentId || typeof window === 'undefined' || typeof Audio === 'undefined') {
      return false;
    }

    const baseUrl = resolveCoreBaseUrl(options.coreBaseUrl);
    const url = `${baseUrl}/v1/voice/synthesize`;

    try {
      const res = await fetch(
        url,
        voiceRequestInit(
          {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              text,
              voice: options.voice || 'kokoro:af_bella+af_heart',
              speed: options.rate || 1.0,
              parallel: true,
            }),
          },
          options.authToken
        )
      );

      if (res.status === 401) {
        surfaceVoiceAuthError(options.onAuthError);
        return false;
      }

      if (!res.ok || this.playId !== currentId) {
        return false;
      }

      const blob = await res.blob();
      if (this.playId !== currentId) return false;

      const objectUrl = URL.createObjectURL(blob);
      const audio = new Audio(objectUrl);
      this.activeAudio = audio;

      return new Promise((resolve) => {
        audio.onended = () => {
          URL.revokeObjectURL(objectUrl);
          this.activeAudio = null;
          resolve(this.playId === currentId);
        };
        audio.onerror = () => {
          URL.revokeObjectURL(objectUrl);
          this.activeAudio = null;
          resolve(false);
        };
        audio.play().catch(() => {
          URL.revokeObjectURL(objectUrl);
          this.activeAudio = null;
          resolve(false);
        });
      });
    } catch {
      return false;
    }
  }
}

export const speechPlayer = new SpeechPlayer();
