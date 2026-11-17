'use client';

import React, { useEffect, useRef, useState, useCallback } from 'react';
import { CameraService, listVideoDevices, type VideoDevice } from '@/lib/vision/camera';
import { computeDHash, shouldSkipInference, hammingDistance } from '@/lib/vision/phash';
import { captureScreen } from '@/lib/vision/screen';

export interface TelemetryData {
  temperature?: number | null;
  temp?: number | null;
  humidity?: number | null;
  hum?: number | null;
  light?: number | null;
  lux?: number | null;
  pressure?: number | null;
  color_hex?: string | null;
  robot_state?: string | null;
}

export interface VisionCompanionHUDProps {
  isOpen: boolean;
  onClose: () => void;
  onAnalyze?: (result: {
    description: string;
    imageBase64: string;
    telemetry?: TelemetryData | null;
  }) => void;
  onPositionChange?: (position: { x: number; y: number } | null) => void;
  initialPrompt?: string;
  coreBaseUrl?: string;
}

export function VisionCompanionHUD({
  isOpen,
  onClose,
  onAnalyze,
  onPositionChange,
  initialPrompt = 'Describe what you see in detail.',
  coreBaseUrl = '',
}: VisionCompanionHUDProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const videoRef = useRef<HTMLVideoElement>(null);
  const cameraServiceRef = useRef<CameraService | null>(null);

  const [devices, setDevices] = useState<VideoDevice[]>([]);
  const [selectedDeviceId, setSelectedDeviceId] = useState<string>('');
  const [isStreaming, setIsStreaming] = useState(false);
  const [cameraError, setCameraError] = useState<string | null>(null);
  const [telemetry, setTelemetry] = useState<TelemetryData | null>(null);
  const [analyzing, setAnalyzing] = useState(false);
  const [lastAnalysis, setLastAnalysis] = useState<string | null>(null);
  const [lastHash, setLastHash] = useState<string | null>(null);
  const [sceneStatus, setSceneStatus] = useState<'live' | 'static'>('live');
  const [prompt, setPrompt] = useState(initialPrompt);

  // Initialize camera service singleton
  if (!cameraServiceRef.current) {
    cameraServiceRef.current = new CameraService();
  }

  // Update HUD screen position for Mascot Gaze tracking
  const updatePosition = useCallback(() => {
    if (!isOpen || !containerRef.current) {
      onPositionChange?.(null);
      return;
    }
    const rect = containerRef.current.getBoundingClientRect();
    const pos = {
      x: rect.left + rect.width / 2,
      y: rect.top + rect.height / 2,
    };
    onPositionChange?.(pos);
  }, [isOpen, onPositionChange]);

  useEffect(() => {
    if (isOpen) {
      updatePosition();
      window.addEventListener('resize', updatePosition);
      window.addEventListener('scroll', updatePosition);
      return () => {
        window.removeEventListener('resize', updatePosition);
        window.removeEventListener('scroll', updatePosition);
      };
    } else {
      onPositionChange?.(null);
    }
  }, [isOpen, updatePosition, onPositionChange]);

  // Enumerate video devices
  useEffect(() => {
    if (!isOpen) return;
    let mounted = true;
    listVideoDevices()
      .then((devs) => {
        if (mounted) {
          setDevices(devs);
          if (devs.length > 0 && !selectedDeviceId) {
            setSelectedDeviceId(devs[0].deviceId);
          }
        }
      })
      .catch(() => {});
    return () => {
      mounted = false;
    };
  }, [isOpen, selectedDeviceId]);

  // Start camera stream when open
  useEffect(() => {
    if (!isOpen) {
      cameraServiceRef.current?.stop();
      setIsStreaming(false);
      return;
    }

    let isCancelled = false;
    const startCam = async () => {
      try {
        setCameraError(null);
        const stream = await cameraServiceRef.current?.start({
          deviceId: selectedDeviceId || undefined,
        });
        if (isCancelled) return;
        if (videoRef.current && stream) {
          videoRef.current.srcObject = stream;
          videoRef.current.play().catch(() => {});
          setIsStreaming(true);
        }
      } catch (err: unknown) {
        if (isCancelled) return;
        const msg = err instanceof Error ? err.message : String(err);
        setCameraError(msg || 'Camera access unavailable');
        setIsStreaming(false);
      }
    };

    void startCam();

    return () => {
      isCancelled = true;
      cameraServiceRef.current?.stop();
      setIsStreaming(false);
    };
  }, [isOpen, selectedDeviceId]);

  // Poll sensor telemetry
  useEffect(() => {
    if (!isOpen) return;
    let active = true;

    const fetchTelemetry = async () => {
      try {
        const base = coreBaseUrl || '';
        const res = await fetch(`${base}/v1/hardware/telemetry`);
        if (res.ok) {
          const data = await res.json();
          if (active) {
            setTelemetry(data);
          }
        }
      } catch {
        // Fallback gracefully if core hardware server unreachable
      }
    };

    void fetchTelemetry();
    const interval = setInterval(fetchTelemetry, 3000);
    return () => {
      active = false;
      clearInterval(interval);
    };
  }, [isOpen, coreBaseUrl]);

  // Periodic perceptual hash check to monitor scene activity
  useEffect(() => {
    if (!isOpen || !isStreaming || !videoRef.current) return;
    const interval = setInterval(() => {
      if (!videoRef.current || videoRef.current.readyState < 2) return;
      try {
        const hash = computeDHash(videoRef.current);
        if (lastHash) {
          const dist = hammingDistance(lastHash, hash);
          setSceneStatus(dist < 8 ? 'static' : 'live');
        }
        setLastHash(hash);
      } catch {
        // Ignore frame read failures
      }
    }, 1500);

    return () => clearInterval(interval);
  }, [isOpen, isStreaming, lastHash]);

  // Frame Capture and Vision Analysis
  const handleSnapAndAnalyze = async () => {
    if (analyzing) return;
    setAnalyzing(true);
    try {
      let b64 = '';
      if (videoRef.current && isStreaming) {
        const frame = cameraServiceRef.current?.captureFrame(videoRef.current);
        if (frame) {
          b64 = frame.base64;
          const currentHash = computeDHash(videoRef.current);
          if (shouldSkipInference(lastHash, currentHash)) {
            setSceneStatus('static');
          }
          setLastHash(currentHash);
        }
      }

      if (!b64) {
        // Screen capture fallback
        const screenData = await captureScreen();
        b64 = screenData.includes(',') ? screenData.split(',')[1] : screenData;
      }

      const base = coreBaseUrl || '';
      const res = await fetch(`${base}/v1/vision/analyze`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          image_base64: b64,
          prompt,
          include_telemetry: true,
        }),
      });

      if (!res.ok) {
        throw new Error(`Vision analysis failed with HTTP ${res.status}`);
      }

      const data = await res.json();
      setLastAnalysis(data.description || 'Scene analyzed.');
      onAnalyze?.({
        description: data.description || '',
        imageBase64: b64,
        telemetry: data.telemetry,
      });
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err);
      setLastAnalysis(`Error: ${msg}`);
    } finally {
      setAnalyzing(false);
    }
  };

  if (!isOpen) return null;

  const tempVal = telemetry?.temp ?? telemetry?.temperature;
  const lightVal = telemetry?.light ?? telemetry?.lux;
  const humVal = telemetry?.hum ?? telemetry?.humidity;

  return (
    <div
      ref={containerRef}
      data-testid="vision-companion-hud"
      className="fixed bottom-24 right-4 z-50 w-80 sm:w-96 rounded-2xl overflow-hidden shadow-2xl backdrop-blur-xl bg-black/60 dark:bg-black/75 border border-white/20 dark:border-white/10 text-white transition-all duration-300 animate-fade-in"
      style={{ minHeight: '340px' }}
    >
      {/* Top HUD Header */}
      <div className="flex items-center justify-between px-3.5 py-2.5 border-b border-white/10 bg-white/5 backdrop-blur-md">
        <div className="flex items-center gap-2">
          <span className="flex h-2.5 w-2.5 rounded-full bg-emerald-400 animate-pulse" />
          <span className="text-xs font-bold tracking-wider uppercase text-potato-300">
            Po Vision HUD
          </span>
          <span
            className={`text-[10px] px-1.5 py-0.5 rounded-full font-mono uppercase ${
              sceneStatus === 'static'
                ? 'bg-amber-500/20 text-amber-300 border border-amber-500/30'
                : 'bg-emerald-500/20 text-emerald-300 border border-emerald-500/30'
            }`}
          >
            {sceneStatus}
          </span>
        </div>

        <div className="flex items-center gap-1.5">
          {devices.length > 1 && (
            <select
              value={selectedDeviceId}
              onChange={(e) => setSelectedDeviceId(e.target.value)}
              className="text-[10px] bg-black/40 border border-white/20 rounded px-1.5 py-0.5 text-white/90 outline-none"
              aria-label="Select camera device"
            >
              {devices.map((d) => (
                <option key={d.deviceId} value={d.deviceId} className="bg-neutral-900 text-white">
                  {d.label}
                </option>
              ))}
            </select>
          )}
          <button
            type="button"
            onClick={onClose}
            aria-label="Close Vision HUD"
            className="p-1 rounded-full hover:bg-white/10 text-white/70 hover:text-white transition-colors"
          >
            <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" />
            </svg>
          </button>
        </div>
      </div>

      {/* Viewfinder Stage */}
      <div className="relative aspect-video w-full bg-neutral-950 flex items-center justify-center overflow-hidden">
        {cameraError ? (
          <div className="p-4 text-center">
            <span className="text-2xl mb-1 block">📷</span>
            <p className="text-xs text-amber-300 font-medium">{cameraError}</p>
            <p className="text-[10px] text-white/50 mt-1">Screen capture available as fallback</p>
          </div>
        ) : (
          <video
            ref={videoRef}
            data-testid="hud-video-element"
            autoPlay
            playsInline
            muted
            className="w-full h-full object-cover"
          />
        )}

        {/* Viewfinder Sci-Fi Reticle & Crosshairs */}
        <div className="absolute inset-0 pointer-events-none flex items-center justify-center">
          {/* Corner Brackets */}
          <div className="absolute top-3 left-3 w-4 h-4 border-t-2 border-l-2 border-potato-400/80" />
          <div className="absolute top-3 right-3 w-4 h-4 border-t-2 border-r-2 border-potato-400/80" />
          <div className="absolute bottom-3 left-3 w-4 h-4 border-b-2 border-l-2 border-potato-400/80" />
          <div className="absolute bottom-3 right-3 w-4 h-4 border-b-2 border-r-2 border-potato-400/80" />

          {/* Center Target Crosshairs */}
          <div className="relative w-8 h-8 flex items-center justify-center opacity-60">
            <div className="absolute w-full h-[1px] bg-potato-400/70" />
            <div className="absolute h-full w-[1px] bg-potato-400/70" />
            <div className="w-2.5 h-2.5 rounded-full border border-potato-300/80" />
          </div>
        </div>

        {/* Floating Sensor Badges Overlaid on Viewfinder */}
        <div className="absolute bottom-2 left-2 right-2 flex flex-wrap items-center gap-1.5 pointer-events-none">
          {tempVal !== undefined && tempVal !== null && (
            <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-mono font-medium backdrop-blur-md bg-black/60 border border-white/20 text-orange-200">
              🌡️ {typeof tempVal === 'number' ? tempVal.toFixed(1) : tempVal}°C
            </span>
          )}
          {lightVal !== undefined && lightVal !== null && (
            <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-mono font-medium backdrop-blur-md bg-black/60 border border-white/20 text-yellow-200">
              💡 {lightVal} lx
            </span>
          )}
          {humVal !== undefined && humVal !== null && (
            <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-mono font-medium backdrop-blur-md bg-black/60 border border-white/20 text-sky-200">
              💧 {typeof humVal === 'number' ? humVal.toFixed(0) : humVal}%
            </span>
          )}
          {telemetry?.robot_state && (
            <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-mono font-medium backdrop-blur-md bg-black/60 border border-white/20 text-purple-200">
              🤖 {telemetry.robot_state}
            </span>
          )}
        </div>
      </div>

      {/* Prompt and Action Controls */}
      <div className="p-3 space-y-2 bg-white/[0.02]">
        <input
          type="text"
          value={prompt}
          onChange={(e) => setPrompt(e.target.value)}
          placeholder="Vision instruction for Po..."
          className="w-full text-xs px-2.5 py-1.5 rounded-lg bg-black/50 border border-white/15 text-white placeholder-white/40 focus:outline-none focus:border-potato-400"
        />

        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={handleSnapAndAnalyze}
            disabled={analyzing}
            className="flex-1 flex items-center justify-center gap-1.5 py-2 px-3 rounded-xl bg-potato-500 hover:bg-potato-600 active:scale-[0.98] text-white text-xs font-semibold shadow-md transition disabled:opacity-50"
          >
            {analyzing ? (
              <>
                <span className="inline-block w-3.5 h-3.5 border-2 border-white/30 border-t-white rounded-full animate-spin" />
                <span>Analyzing (SAMP)...</span>
              </>
            ) : (
              <>
                <svg className="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M3 9a2 2 0 012-2h.93a2 2 0 001.664-.89l.812-1.22A2 2 0 0110.07 4h3.86a2 2 0 011.664.89l.812 1.22A2 2 0 0018.07 7H19a2 2 0 012 2v9a2 2 0 01-2 2H5a2 2 0 01-2-2V9z" />
                  <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M15 13a3 3 0 11-6 0 3 3 0 016 0z" />
                </svg>
                <span>Snap & Analyze</span>
              </>
            )}
          </button>
        </div>

        {/* Recent Analysis Output */}
        {lastAnalysis && (
          <div className="p-2 rounded-lg bg-white/5 border border-white/10 text-[11px] text-white/90 leading-relaxed max-h-24 overflow-y-auto scrollbar-thin">
            <span className="text-potato-300 font-semibold mr-1">Result:</span>
            {lastAnalysis}
          </div>
        )}
      </div>
    </div>
  );
}
