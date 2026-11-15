'use client';

import React, { useState, useRef, useCallback, useEffect } from 'react';
import { coreBaseUrl } from '@/components/providers/CoreProvider';
import { triggerHapticPoke } from '@/lib/avatar/potato-physics';
import { speechPlayer } from '@/lib/voice/speech';

export interface VoiceAmbientOrbProps {
  onTranscript: (text: string) => void;
  disabled?: boolean;
  isSpeaking?: boolean;
  onInterrupt?: () => void;
  className?: string;
  duplexMode?: boolean;
  duplexState?: 'idle' | 'listening' | 'po_speaking' | 'overlapping' | 'interrupted';
  lastBackchannel?: string | null;
  lastBargeIn?: boolean;
  onDuplexStateChange?: (state: string) => void;
  handsFree?: boolean;
  handsFreeState?: 'idle' | 'listening' | 'speaking' | 'committing';
  onToggleHandsFree?: () => void;
}

export function VoiceAmbientOrb({
  onTranscript,
  disabled = false,
  isSpeaking = false,
  onInterrupt,
  className = '',
  duplexMode = false,
  duplexState,
  lastBackchannel = null,
  lastBargeIn = false,
  onDuplexStateChange,
  handsFree = false,
  handsFreeState = 'idle',
  onToggleHandsFree,
}: VoiceAmbientOrbProps) {
  const [recording, setRecording] = useState(false);
  const [transcribing, setTranscribing] = useState(false);
  const [audioLevel, setAudioLevel] = useState<number>(0);
  const mediaRecorderRef = useRef<MediaRecorder | null>(null);
  const chunksRef = useRef<Blob[]>([]);
  const audioContextRef = useRef<AudioContext | null>(null);
  const analyserRef = useRef<AnalyserNode | null>(null);
  const animationFrameRef = useRef<number | null>(null);

  const cleanupAudioAnalysis = useCallback(() => {
    if (animationFrameRef.current !== null) {
      if (typeof cancelAnimationFrame === 'function') {
        cancelAnimationFrame(animationFrameRef.current);
      }
      animationFrameRef.current = null;
    }
    if (audioContextRef.current) {
      try {
        if (audioContextRef.current.state !== 'closed') {
          audioContextRef.current.close().catch(() => {});
        }
      } catch {
        // Ignore AudioContext close errors
      }
      audioContextRef.current = null;
    }
    analyserRef.current = null;
    setAudioLevel(0);
  }, []);

  useEffect(() => {
    return () => {
      cleanupAudioAnalysis();
    };
  }, [cleanupAudioAnalysis]);

  const stopRecording = useCallback(() => {
    cleanupAudioAnalysis();
    if (mediaRecorderRef.current && mediaRecorderRef.current.state !== 'inactive') {
      mediaRecorderRef.current.stop();
    }
    triggerHapticPoke();
  }, [cleanupAudioAnalysis]);

  const startRecording = useCallback(async () => {
    try {
      if (!navigator?.mediaDevices?.getUserMedia) {
        alert('Microphone access is not supported on this device/browser.');
        return;
      }

      // If Potaeto is speaking, interrupt immediately
      if (isSpeaking || speechPlayer.isSpeaking()) {
        speechPlayer.stop();
        onInterrupt?.();
      }

      triggerHapticPoke();
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      chunksRef.current = [];

      // Setup Web Audio API Analyser for real-time voice reactivity
      try {
        const AudioCtx =
          typeof window !== 'undefined'
            ? window.AudioContext ||
              (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext
            : null;

        if (AudioCtx) {
          const audioCtx = new AudioCtx();
          audioContextRef.current = audioCtx;
          if (audioCtx.state === 'suspended') {
            audioCtx.resume().catch(() => {});
          }
          if (typeof audioCtx.createMediaStreamSource === 'function') {
            const source = audioCtx.createMediaStreamSource(stream);
            const analyser = audioCtx.createAnalyser();
            analyser.fftSize = 128;
            analyser.smoothingTimeConstant = 0.4;
            source.connect(analyser);
            analyserRef.current = analyser;

            const dataArray = new Uint8Array(analyser.frequencyBinCount);

            const analyzeAudio = () => {
              if (!analyserRef.current) return;
              analyserRef.current.getByteFrequencyData(dataArray);

              let sum = 0;
              for (let i = 0; i < dataArray.length; i++) {
                sum += dataArray[i];
              }
              const avg = sum / (dataArray.length || 1);
              const normalized = Math.min(1, Math.max(0, avg / 120));
              setAudioLevel(normalized);

              // Voice barge-in: If user speaks while assistant is still speaking, stop TTS immediately
              if ((isSpeaking || speechPlayer.isSpeaking()) && normalized > 0.22) {
                speechPlayer.stop();
                onInterrupt?.();
              }

              if (typeof requestAnimationFrame === 'function') {
                animationFrameRef.current = requestAnimationFrame(analyzeAudio);
              }
            };

            analyzeAudio();
          }
        }
      } catch (err) {
        console.warn('AudioContext analysis not initialized:', err);
      }

      if (typeof MediaRecorder === 'undefined') {
        return;
      }

      const mimeType =
        MediaRecorder.isTypeSupported('audio/webm;codecs=opus')
          ? 'audio/webm;codecs=opus'
          : MediaRecorder.isTypeSupported('audio/webm')
            ? 'audio/webm'
            : '';

      const recorder = mimeType ? new MediaRecorder(stream, { mimeType }) : new MediaRecorder(stream);
      mediaRecorderRef.current = recorder;

      recorder.ondataavailable = (event) => {
        if (event.data && event.data.size > 0) {
          chunksRef.current.push(event.data);
        }
      };

      recorder.onstop = async () => {
        cleanupAudioAnalysis();
        stream.getTracks().forEach((track) => track.stop());
        setRecording(false);

        if (chunksRef.current.length === 0) return;

        setTranscribing(true);
        try {
          const audioBlob = new Blob(chunksRef.current, {
            type: recorder.mimeType || 'audio/webm',
          });
          const formData = new FormData();
          formData.append('file', audioBlob, 'speech.webm');

          const baseUrl = coreBaseUrl();
          const response = await fetch(`${baseUrl}/v1/voice/transcribe`, {
            method: 'POST',
            body: formData,
          });

          if (response.ok) {
            const data = (await response.json()) as { text?: string };
            if (data.text && data.text.trim()) {
              onTranscript(data.text.trim());
            }
          }
        } catch (err) {
          console.error('Transcription error:', err);
        } finally {
          setTranscribing(false);
        }
      };

      recorder.start(250);
      setRecording(true);
    } catch (err) {
      console.error('Failed to access microphone:', err);
      cleanupAudioAnalysis();
      setRecording(false);
      setTranscribing(false);
    }
  }, [cleanupAudioAnalysis, isSpeaking, onInterrupt, onTranscript]);

  const handleToggle = () => {
    if (disabled || transcribing || (handsFree && handsFreeState === 'committing')) return;

    // Instant Barge-in / Interrupt: if Potaeto is speaking, immediately stop TTS playback
    if (isSpeaking || speechPlayer.isSpeaking()) {
      speechPlayer.stop();
      onInterrupt?.();
      if (handsFree) {
        return;
      }
      // If not already recording, transition immediately to listening
      if (!recording) {
        void startRecording();
        return;
      }
    }

    if (handsFree) {
      if (onToggleHandsFree) {
        onToggleHandsFree();
      } else {
        onInterrupt?.();
      }
      return;
    }

    if (recording) {
      stopRecording();
    } else {
      void startRecording();
    }
  };

  const isCommitting = transcribing || (handsFree && handsFreeState === 'committing');
  const isHandsFreeSpeaking = handsFree && handsFreeState === 'speaking';
  const isHandsFreeListening = handsFree && handsFreeState === 'listening';

  const effectiveIsSpeaking = isSpeaking || duplexState === 'po_speaking';
  const effectiveIsListening =
    recording || duplexState === 'listening' || isHandsFreeSpeaking || isHandsFreeListening;
  const isInterrupted = lastBargeIn || duplexState === 'interrupted';
  const isOverlapping = duplexState === 'overlapping';

  return (
    <div className={`relative flex flex-col items-center justify-center ${className}`}>
      {/* Hands-Free Auto Mode Status Badge */}
      {handsFree && (
        <button
          type="button"
          onClick={onToggleHandsFree}
          data-testid="hands-free-status-badge"
          className={`mb-2 flex items-center gap-1.5 px-3 py-0.5 rounded-full text-[11px] font-semibold border shadow-xs animate-fade-in select-none cursor-pointer transition-all ${
            handsFreeState === 'committing'
              ? 'bg-amber-500/20 text-amber-700 dark:text-amber-300 border-amber-500/35 hover:bg-amber-500/30'
              : handsFreeState === 'speaking'
                ? 'bg-red-500/20 text-red-700 dark:text-red-300 border-red-500/35 hover:bg-red-500/30'
                : 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/30 hover:bg-emerald-500/25'
          }`}
          title="Click to toggle Hands-Free Mode"
        >
          <span className="relative flex h-2 w-2">
            <span
              className={`animate-ping absolute inline-flex h-full w-full rounded-full opacity-75 ${
                handsFreeState === 'committing'
                  ? 'bg-amber-400'
                  : handsFreeState === 'speaking'
                    ? 'bg-red-400'
                    : 'bg-emerald-400'
              }`}
            />
            <span
              className={`relative inline-flex rounded-full h-2 w-2 ${
                handsFreeState === 'committing'
                  ? 'bg-amber-500'
                  : handsFreeState === 'speaking'
                    ? 'bg-red-500'
                    : 'bg-emerald-500'
              }`}
            />
          </span>
          <span>🎙️ Auto Hands-Free</span>
          {handsFreeState && handsFreeState !== 'idle' && (
            <span className="text-[10px] opacity-75 uppercase tracking-wider font-mono">
              · {handsFreeState}
            </span>
          )}
        </button>
      )}

      {/* Duplex Mode Status Badge (shown when duplexMode is active and not handsFree) */}
      {duplexMode && !handsFree && (
        <button
          type="button"
          onClick={onToggleHandsFree}
          data-testid="duplex-status-badge"
          className="mb-2 flex items-center gap-1.5 px-3 py-0.5 rounded-full text-[11px] font-semibold bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/30 shadow-xs animate-fade-in select-none hover:bg-emerald-500/25 cursor-pointer transition-all"
          title="Click to enable Auto Hands-Free Mode"
        >
          <span className="relative flex h-2 w-2">
            <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-emerald-400 opacity-75" />
            <span className="relative inline-flex rounded-full h-2 w-2 bg-emerald-500" />
          </span>
          <span>✨ Duplex Live · Tap for Hands-Free</span>
        </button>
      )}

      {/* Floating Micro-Indicators for Backchannel and Barge-in */}
      {lastBackchannel && (
        <div
          data-testid="backchannel-indicator"
          className="absolute -top-7 px-2.5 py-0.5 rounded-full bg-amber-500/20 text-amber-800 dark:text-amber-200 border border-amber-500/35 text-[11px] font-semibold shadow-xs animate-bounce z-20 pointer-events-none select-none"
        >
          👂 &quot;{lastBackchannel}&quot;
        </div>
      )}

      {isInterrupted && (
        <div
          data-testid="barge-in-indicator"
          className="absolute -top-7 px-2.5 py-0.5 rounded-full bg-rose-500/25 text-rose-700 dark:text-rose-300 border border-rose-500/40 text-[11px] font-bold shadow-md animate-pulse z-20 pointer-events-none select-none"
        >
          ⚡ Interrupted
        </div>
      )}

      {/* Ambient Pulsating & Audio-Reactive Rings */}
      {isOverlapping ? (
        <>
          {/* Overlapping duel-speech glow rings */}
          <span
            data-testid="overlapping-ring-outer"
            className="absolute -inset-6 rounded-full bg-rose-500/30 blur-xl animate-pulse pointer-events-none"
          />
          <span
            data-testid="overlapping-ring-inner"
            className="absolute -inset-3 rounded-full bg-amber-400/40 blur-md animate-ping pointer-events-none [animation-duration:1s]"
          />
        </>
      ) : isCommitting ? (
        <>
          {/* Gold Ripple Rings for Auto-Commit / Transcription */}
          <span
            data-testid="committing-ring-outer"
            className="absolute -inset-5 rounded-full bg-amber-400/30 blur-xl animate-pulse pointer-events-none [animation-duration:1s]"
          />
          <span
            data-testid="committing-ring-inner"
            className="absolute -inset-2.5 rounded-full bg-yellow-400/40 blur-md animate-ping pointer-events-none [animation-duration:1.6s]"
          />
        </>
      ) : isHandsFreeSpeaking || (recording && effectiveIsListening) ? (
        <>
          {/* Dynamic real-time audio-reactive glowing rings */}
          <span
            data-testid="audio-reactive-outer"
            className="absolute rounded-full bg-red-500/25 blur-xl pointer-events-none transition-all duration-75"
            style={{
              inset: `-${16 + Math.round(audioLevel * 28)}px`,
              opacity: 0.35 + audioLevel * 0.65,
              transform: `scale(${1 + audioLevel * 0.35})`,
            }}
          />
          <span
            data-testid="audio-reactive-inner"
            className="absolute rounded-full bg-rose-500/35 blur-md pointer-events-none transition-all duration-75"
            style={{
              inset: `-${8 + Math.round(audioLevel * 16)}px`,
              opacity: 0.45 + audioLevel * 0.55,
              transform: `scale(${1 + audioLevel * 0.2})`,
            }}
          />
          <span className="absolute -inset-2 rounded-full bg-red-400/50 blur-xs animate-ping pointer-events-none [animation-duration:1.5s]" />
        </>
      ) : isHandsFreeListening ? (
        <>
          {/* Subtle pulsating green/cyan rings for Hands-Free Listening */}
          <span
            data-testid="hands-free-listening-ring"
            className="absolute -inset-4 rounded-full bg-emerald-500/20 blur-lg animate-pulse pointer-events-none [animation-duration:2s]"
          />
          <span className="absolute -inset-2 rounded-full bg-teal-400/25 blur-xs pointer-events-none animate-ping [animation-duration:3s]" />
        </>
      ) : effectiveIsSpeaking ? (
        <>
          {/* Warm Amber Rhythmic Soundwave Rings for Speaking Mode */}
          <span
            data-testid="speaking-ring-outer"
            className="absolute -inset-5 rounded-full bg-amber-500/25 blur-xl animate-pulse pointer-events-none [animation-duration:1.2s]"
          />
          <span
            data-testid="speaking-ring-inner"
            className="absolute -inset-2.5 rounded-full bg-yellow-400/35 blur-md pointer-events-none animate-ping [animation-duration:2.4s]"
          />
          <span className="absolute -inset-1 rounded-full bg-amber-400/30 blur-xs pointer-events-none animate-pulse" />
        </>
      ) : (
        <span className="absolute -inset-2.5 rounded-full bg-gradient-to-tr from-amber-500/20 via-potato-400/25 to-yellow-500/20 blur-md pointer-events-none transition-all duration-700" />
      )}

      {/* Main Glowing Circular Orb Button */}
      <button
        type="button"
        onClick={handleToggle}
        disabled={disabled || isCommitting}
        aria-label={
          isCommitting
            ? 'Processing speech'
            : isHandsFreeSpeaking
              ? 'Listening to speech'
              : isHandsFreeListening
                ? 'Hands-free auto listening'
                : effectiveIsListening
                  ? 'Stop recording speech'
                  : effectiveIsSpeaking
                    ? 'Interrupt speech and talk'
                    : 'Tap to speak'
        }
        title={
          isCommitting
            ? 'Processing speech...'
            : isHandsFreeSpeaking
              ? 'Listening... speak freely'
              : isHandsFreeListening
                ? 'Auto Hands-Free Listening'
                : effectiveIsListening
                  ? 'Tap to send voice message'
                  : effectiveIsSpeaking
                    ? 'Tap to interrupt speech and talk'
                    : 'Tap to speak with Potaeto'
        }
        className={`relative z-10 flex items-center justify-center w-16 h-16 sm:w-20 sm:h-20 rounded-full text-white shadow-xl transition-all duration-200 outline-none select-none ${
          isOverlapping
            ? 'bg-gradient-to-tr from-rose-600 via-amber-500 to-red-600 shadow-rose-500/50 scale-105 animate-pulse'
            : isInterrupted
              ? 'bg-gradient-to-tr from-rose-600 to-amber-600 shadow-rose-500/60 scale-105'
              : isCommitting
                ? 'bg-gradient-to-tr from-amber-600 to-yellow-500 shadow-amber-500/50 cursor-wait animate-pulse'
                : isHandsFreeSpeaking || (recording && effectiveIsListening)
                  ? 'bg-gradient-to-tr from-red-600 to-rose-500 shadow-red-500/50 scale-105'
                  : isHandsFreeListening
                    ? 'bg-gradient-to-tr from-emerald-600 via-teal-500 to-emerald-500 shadow-emerald-500/40 hover:scale-105 active:scale-95'
                    : effectiveIsSpeaking
                      ? 'bg-gradient-to-tr from-amber-600 via-potato-500 to-yellow-500 shadow-amber-500/50 hover:scale-105 active:scale-95'
                      : 'bg-gradient-to-tr from-amber-500 via-potato-500 to-amber-600 shadow-potato-500/35 hover:scale-105 active:scale-95'
        } ${disabled ? 'opacity-50 cursor-not-allowed' : ''}`}
      >
        {isCommitting ? (
          <svg className="w-7 h-7 sm:w-8 sm:h-8 animate-spin" viewBox="0 0 24 24" fill="none">
            <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
            <path
              className="opacity-75"
              fill="currentColor"
              d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"
            />
          </svg>
        ) : isHandsFreeSpeaking || (recording && effectiveIsListening) ? (
          <div className="flex flex-col items-center">
            {/* Square Stop Icon that pulses slightly with user voice level */}
            <div
              className="w-5 h-5 sm:w-6 sm:h-6 bg-white rounded-md shadow-xs transition-transform duration-75"
              style={{ transform: `scale(${1 + audioLevel * 0.25})` }}
            />
          </div>
        ) : effectiveIsSpeaking ? (
          /* Warm Amber Rhythmic Soundwave Graphic */
          <div
            data-testid="speaking-soundwave-bars"
            className="flex items-center justify-center gap-1 h-7 px-1"
          >
            <span className="w-1 bg-white rounded-full animate-soundwave-1" />
            <span className="w-1.5 bg-white rounded-full animate-soundwave-2" />
            <span className="w-1 bg-white rounded-full animate-soundwave-3" />
            <span className="w-1.5 bg-white rounded-full animate-soundwave-4" />
            <span className="w-1 bg-white rounded-full animate-soundwave-5" />
          </div>
        ) : (
          <svg
            className="w-7 h-7 sm:w-8 sm:h-8 drop-shadow-sm"
            fill="none"
            stroke="currentColor"
            viewBox="0 0 24 24"
          >
            <path
              strokeLinecap="round"
              strokeLinejoin="round"
              strokeWidth={2.2}
              d="M19 11a7 7 0 01-7 7m0 0a7 7 0 01-7-7m7 7v4m0 0H8m4 0h4m-4-8a3 3 0 01-3-3V5a3 3 0 116 0v6a3 3 0 01-3 3z"
            />
          </svg>
        )}
      </button>

      {/* Subtitle Status */}
      <span className="mt-2 text-xs font-medium text-[var(--muted)]">
        {isInterrupted
          ? '⚡ Interrupted'
          : isOverlapping
            ? 'Simultaneous talk...'
            : isCommitting
              ? 'Processing speech...'
              : effectiveIsSpeaking
                ? duplexMode || handsFree
                  ? 'Po speaking... speak to interrupt'
                  : 'Speaking... tap to interrupt'
                : isHandsFreeSpeaking
                  ? 'Listening... speak freely'
                  : isHandsFreeListening
                    ? 'Auto listening... speak anytime'
                    : effectiveIsListening
                      ? duplexMode
                        ? 'Listening live... speak anytime'
                        : 'Listening... tap to send'
                      : 'Tap to talk'}
      </span>
    </div>
  );
}
