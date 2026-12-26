'use client';

import React, { useState, useEffect, useCallback, useMemo } from 'react';
import { speechPlayer } from '@/modules/voice/lib/speech';

export interface VoiceStudioModalProps {
  isOpen: boolean;
  onClose: () => void;
  selectedVoice: string;
  onSelectVoice: (voiceId: string) => void;
  speechSpeed: number;
  onSpeedChange: (speed: number) => void;
}

export type TtsEngine = 'kokoro' | 'supertonic' | 'piper';

export function VoiceStudioModal({
  isOpen,
  onClose,
  selectedVoice,
  onSelectVoice,
  speechSpeed,
  onSpeedChange,
}: VoiceStudioModalProps) {
  // Derive engine from selectedVoice
  const initialEngine: TtsEngine = useMemo(() => {
    if (selectedVoice.startsWith('supertonic')) return 'supertonic';
    if (selectedVoice.startsWith('en_US-') || selectedVoice.includes('piper')) return 'piper';
    return 'kokoro';
  }, [selectedVoice]);

  const [engine, setEngine] = useState<TtsEngine>(initialEngine);
  const [speed, setSpeed] = useState<number>(speechSpeed || 1.0);
  const [kokoroPreset, setKokoroPreset] = useState<string>('blend');
  const [blendRatio, setBlendRatio] = useState<number>(0.65); // 0.65 Bella, 0.35 Heart
  const [supertonicStyle, setSupertonicStyle] = useState<string>('F1');
  const [supertonicSteps, setSupertonicSteps] = useState<number>(4);
  const [isPreviewPlaying, setIsPreviewPlaying] = useState<boolean>(false);
  const [previewLoading, setPreviewLoading] = useState<boolean>(false);

  // Sync state when modal opens or selectedVoice changes
  useEffect(() => {
    if (selectedVoice.startsWith('supertonic:')) {
      setEngine('supertonic');
      const style = selectedVoice.replace('supertonic:', '').trim();
      setSupertonicStyle(style || 'F1');
    } else if (selectedVoice.startsWith('en_US-') || selectedVoice.includes('piper')) {
      setEngine('piper');
    } else {
      setEngine('kokoro');
      if (selectedVoice.includes('+') || selectedVoice.includes('*')) {
        setKokoroPreset('blend');
      } else if (selectedVoice.includes('af_heart')) {
        setKokoroPreset('af_heart');
      } else if (selectedVoice.includes('af_bella')) {
        setKokoroPreset('af_bella');
      } else if (selectedVoice.includes('af_nicole')) {
        setKokoroPreset('af_nicole');
      } else if (selectedVoice.includes('am_adam')) {
        setKokoroPreset('am_adam');
      }
    }
  }, [selectedVoice, isOpen]);

  // Compute final voice string
  const currentVoiceString = useMemo(() => {
    if (engine === 'piper') {
      return 'en_US-lessac-medium';
    }
    if (engine === 'supertonic') {
      return `supertonic:${supertonicStyle}`;
    }
    // Kokoro
    if (kokoroPreset === 'blend') {
      const bellaW = Math.round(blendRatio * 100) / 100;
      const heartW = Math.round((1 - blendRatio) * 100) / 100;
      return `kokoro:${bellaW}*af_bella+${heartW}*af_heart`;
    }
    return `kokoro:${kokoroPreset}`;
  }, [engine, kokoroPreset, blendRatio, supertonicStyle]);

  const handleApply = useCallback(() => {
    onSelectVoice(currentVoiceString);
    onSpeedChange(speed);
    try {
      localStorage.setItem('potaeto_voice_persona', currentVoiceString);
      localStorage.setItem('potaeto_voice_speed', String(speed));
      localStorage.setItem('potaeto_voice_engine', engine);
    } catch {
      // Ignore storage errors
    }
    onClose();
  }, [currentVoiceString, onSelectVoice, speed, onSpeedChange, engine, onClose]);

  const handlePreview = useCallback(async () => {
    if (isPreviewPlaying) {
      speechPlayer.stop();
      setIsPreviewPlaying(false);
      return;
    }

    setPreviewLoading(true);
    const sampleText =
      engine === 'supertonic'
        ? "Hello! I am Po, speaking with SuperTonic 3 flow matching."
        : engine === 'piper'
          ? "Hello! I am Po, speaking with Piper fast on-device voice."
          : "Hello! I am Po, speaking with Kokoro 24-kilohertz studio voice.";

    try {
      setIsPreviewPlaying(true);
      await speechPlayer.speak(sampleText, {
        voice: currentVoiceString,
        rate: speed,
      });
    } finally {
      setIsPreviewPlaying(false);
      setPreviewLoading(false);
    }
  }, [isPreviewPlaying, engine, currentVoiceString, speed]);

  if (!isOpen) return null;

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="voice-studio-title"
      className="fixed inset-0 z-50 flex items-center justify-center p-3 sm:p-4 bg-black/60 backdrop-blur-xs animate-fade-in"
    >
      <div
        className="relative w-full max-w-md rounded-2xl bg-[var(--card)] border border-[var(--card-border)] shadow-2xl overflow-hidden flex flex-col max-h-[90vh]"
      >
        {/* Header */}
        <div className="flex items-center justify-between px-4 py-3 border-b border-[var(--card-border)] bg-[var(--card)]">
          <div className="flex items-center gap-2">
            <span className="text-lg">🎙️</span>
            <div>
              <h2 id="voice-studio-title" className="text-sm font-bold text-[var(--foreground)]">
                Voice &amp; Audio Studio
              </h2>
              <p className="text-[10px] text-[var(--muted)]">
                Customize Po&apos;s TTS model, tonality, &amp; pacing
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close voice settings"
            className="btn-ghost p-1.5 rounded-full text-[var(--muted)] hover:text-[var(--foreground)]"
          >
            <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" />
            </svg>
          </button>
        </div>

        {/* Content Body */}
        <div className="flex-1 overflow-y-auto p-4 space-y-4 text-xs">
          {/* Engine Selector */}
          <div>
            <label className="block text-[11px] font-semibold text-[var(--foreground)] mb-1.5">
              TTS Synthesis Engine
            </label>
            <div className="grid grid-cols-3 gap-1.5">
              <button
                type="button"
                onClick={() => setEngine('kokoro')}
                aria-label="Select Kokoro 24kHz engine"
                className={`p-2 rounded-xl text-left border transition-all ${
                  engine === 'kokoro'
                    ? 'bg-potato-500/15 border-potato-500 text-potato-700 dark:text-potato-300 font-semibold shadow-xs'
                    : 'border-[var(--card-border)] hover:border-potato-300 text-[var(--foreground)]'
                }`}
              >
                <div className="text-sm">🥔 Kokoro</div>
                <div className="text-[9px] text-[var(--muted)] mt-0.5">24kHz Studio</div>
              </button>

              <button
                type="button"
                onClick={() => setEngine('supertonic')}
                aria-label="Select SuperTonic 3 flow matching engine"
                className={`p-2 rounded-xl text-left border transition-all ${
                  engine === 'supertonic'
                    ? 'bg-potato-500/15 border-potato-500 text-potato-700 dark:text-potato-300 font-semibold shadow-xs'
                    : 'border-[var(--card-border)] hover:border-potato-300 text-[var(--foreground)]'
                }`}
              >
                <div className="text-sm">⚡ SuperTonic 3</div>
                <div className="text-[9px] text-[var(--muted)] mt-0.5">Flow Matching</div>
              </button>

              <button
                type="button"
                onClick={() => setEngine('piper')}
                aria-label="Select Piper low latency engine"
                className={`p-2 rounded-xl text-left border transition-all ${
                  engine === 'piper'
                    ? 'bg-potato-500/15 border-potato-500 text-potato-700 dark:text-potato-300 font-semibold shadow-xs'
                    : 'border-[var(--card-border)] hover:border-potato-300 text-[var(--foreground)]'
                }`}
              >
                <div className="text-sm">🚀 Piper</div>
                <div className="text-[9px] text-[var(--muted)] mt-0.5">Low Latency</div>
              </button>
            </div>
          </div>

          {/* Engine-specific Voice & Tonality Options */}
          {engine === 'kokoro' && (
            <div className="space-y-3 bg-[var(--card-border)]/20 p-3 rounded-xl border border-[var(--card-border)]/50">
              <label className="block text-[11px] font-semibold text-[var(--foreground)]">
                Kokoro Voice Persona
              </label>
              <div className="grid grid-cols-2 gap-1.5">
                {[
                  { id: 'blend', label: '🥔 Po Blend', desc: 'Bella + Heart' },
                  { id: 'af_heart', label: '💖 Heart', desc: 'Warm companion' },
                  { id: 'af_bella', label: '✨ Bella', desc: 'Crisp & executive' },
                  { id: 'af_nicole', label: '📖 Nicole', desc: 'Calm narrative' },
                  { id: 'am_adam', label: '🎙️ Adam', desc: 'Resonant male' },
                ].map((item) => (
                  <button
                    key={item.id}
                    type="button"
                    onClick={() => setKokoroPreset(item.id)}
                    className={`p-1.5 rounded-lg border text-left transition-all ${
                      kokoroPreset === item.id
                        ? 'bg-potato-500/20 border-potato-500 font-semibold text-potato-800 dark:text-potato-200'
                        : 'border-[var(--card-border)]/60 text-[var(--foreground)] hover:border-potato-300'
                    }`}
                  >
                    <div className="font-medium text-xs">{item.label}</div>
                    <div className="text-[9px] text-[var(--muted)]">{item.desc}</div>
                  </button>
                ))}
              </div>

              {/* Blend Ratio Slider when Po Blend is selected */}
              {kokoroPreset === 'blend' && (
                <div className="pt-2 border-t border-[var(--card-border)]/40">
                  <div className="flex justify-between items-center mb-1">
                    <span className="text-[10px] text-[var(--muted)]">Warmth (Heart)</span>
                    <span className="font-mono text-[10px] text-potato-600 dark:text-potato-400 font-semibold">
                      {Math.round((1 - blendRatio) * 100)}% Heart / {Math.round(blendRatio * 100)}% Bella
                    </span>
                    <span className="text-[10px] text-[var(--muted)]">Clarity (Bella)</span>
                  </div>
                  <input
                    type="range"
                    min="0"
                    max="1"
                    step="0.05"
                    value={blendRatio}
                    onChange={(e) => setBlendRatio(parseFloat(e.target.value))}
                    className="w-full accent-potato-500 cursor-pointer"
                  />
                </div>
              )}
            </div>
          )}

          {engine === 'supertonic' && (
            <div className="space-y-3 bg-[var(--card-border)]/20 p-3 rounded-xl border border-[var(--card-border)]/50">
              <label className="block text-[11px] font-semibold text-[var(--foreground)]">
                SuperTonic 3 Tonality Style
              </label>
              <div className="grid grid-cols-2 sm:grid-cols-3 gap-1.5">
                {[
                  { id: 'F1', label: 'F1 Expressive', desc: 'Warm Female' },
                  { id: 'F2', label: 'F2 Bright', desc: 'Upbeat Female' },
                  { id: 'F3', label: 'F3 Soft', desc: 'Gentle Female' },
                  { id: 'M1', label: 'M1 Resonant', desc: 'Deep Male' },
                  { id: 'M2', label: 'M2 Casual', desc: 'Direct Male' },
                ].map((item) => (
                  <button
                    key={item.id}
                    type="button"
                    onClick={() => setSupertonicStyle(item.id)}
                    className={`p-1.5 rounded-lg border text-left transition-all ${
                      supertonicStyle === item.id
                        ? 'bg-potato-500/20 border-potato-500 font-semibold text-potato-800 dark:text-potato-200'
                        : 'border-[var(--card-border)]/60 text-[var(--foreground)] hover:border-potato-300'
                    }`}
                  >
                    <div className="font-medium text-xs">{item.label}</div>
                    <div className="text-[9px] text-[var(--muted)]">{item.desc}</div>
                  </button>
                ))}
              </div>

              {/* Diffusion Steps */}
              <div className="pt-2 border-t border-[var(--card-border)]/40">
                <div className="flex justify-between items-center mb-1">
                  <span className="text-[10px] text-[var(--muted)]">Diffusion Quality</span>
                  <span className="font-mono text-[10px] text-potato-600 dark:text-potato-400 font-semibold">
                    {supertonicSteps === 2 ? '2 Steps (Fast ~150ms)' : supertonicSteps === 4 ? '4 Steps (Balanced)' : '8 Steps (Studio HD)'}
                  </span>
                </div>
                <div className="flex gap-2">
                  {[2, 4, 8].map((s) => (
                    <button
                      key={s}
                      type="button"
                      onClick={() => setSupertonicSteps(s)}
                      className={`flex-1 py-1 rounded-md text-[10px] font-semibold border ${
                        supertonicSteps === s
                          ? 'bg-potato-500 text-white border-potato-500 shadow-xs'
                          : 'border-[var(--card-border)] text-[var(--muted)]'
                      }`}
                    >
                      {s} Steps
                    </button>
                  ))}
                </div>
              </div>
            </div>
          )}

          {/* Speech Rate / Pacing Slider */}
          <div>
            <div className="flex justify-between items-center mb-1">
              <label htmlFor="voice-speed-slider" className="text-[11px] font-semibold text-[var(--foreground)]">
                Speech Rate &amp; Pacing
              </label>
              <span className="font-mono text-[11px] text-potato-600 dark:text-potato-400 font-semibold">
                {speed.toFixed(2)}x {speed < 0.95 ? '(Relaxed)' : speed > 1.15 ? '(Brisk)' : '(Normal)'}
              </span>
            </div>
            <input
              id="voice-speed-slider"
              type="range"
              min="0.75"
              max="1.50"
              step="0.05"
              value={speed}
              onChange={(e) => setSpeed(parseFloat(e.target.value))}
              className="w-full accent-potato-500 cursor-pointer"
            />
            <div className="flex justify-between text-[9px] text-[var(--muted)] mt-0.5">
              <span>0.75x</span>
              <span>1.0x</span>
              <span>1.5x</span>
            </div>
          </div>
        </div>

        {/* Footer Actions */}
        <div className="p-3 bg-[var(--card-border)]/15 border-t border-[var(--card-border)] flex items-center justify-between gap-2">
          {/* Test / Preview Button */}
          <button
            type="button"
            onClick={handlePreview}
            disabled={previewLoading}
            aria-label={isPreviewPlaying ? 'Stop Voice Preview' : 'Preview Voice'}
            className={`px-3 py-1.5 rounded-xl text-xs font-semibold flex items-center gap-1.5 transition-all ${
              isPreviewPlaying
                ? 'bg-rose-500/20 text-rose-600 border border-rose-500/30'
                : 'bg-[var(--card)] text-[var(--foreground)] border border-[var(--card-border)] hover:border-potato-400'
            }`}
          >
            {previewLoading ? (
              <span className="animate-spin text-xs">⏳</span>
            ) : isPreviewPlaying ? (
              <span>⏹️ Stop</span>
            ) : (
              <span>▶️ Preview Voice</span>
            )}
          </button>

          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={onClose}
              className="btn-ghost px-3 py-1.5 rounded-xl text-xs"
            >
              Cancel
            </button>
            <button
              type="button"
              onClick={handleApply}
              aria-label="Save & Apply"
              className="btn-primary px-4 py-1.5 rounded-xl text-xs font-semibold shadow-xs"
            >
              Save &amp; Apply
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
