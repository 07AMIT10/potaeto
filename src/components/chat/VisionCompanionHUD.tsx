'use client';

import React, { useEffect, useRef, useState, useCallback, useMemo } from 'react';
import { CameraService, listVideoDevices, type VideoDevice } from '@/lib/vision/camera';
import { computeDHash, shouldSkipInference, hammingDistance } from '@/lib/vision/phash';
import { captureScreen } from '@/lib/vision/screen';
import {
  MAX_UPLOAD_BYTES,
  isSupportedImageFile,
  readFileAsDataUrl,
  stripDataUrlPrefix,
} from '@/lib/vision/image';
import { CoreClient } from '@/lib/core/client';
import type { VisionAnalyzeResult } from '@/lib/core/types';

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
  const fileInputRef = useRef<HTMLInputElement>(null);

  const client = useMemo(() => new CoreClient(coreBaseUrl), [coreBaseUrl]);

  const [devices, setDevices] = useState<VideoDevice[]>([]);
  const [selectedDeviceId, setSelectedDeviceId] = useState<string>('');
  const [isStreaming, setIsStreaming] = useState(false);
  const [cameraError, setCameraError] = useState<string | null>(null);
  const [captureNote, setCaptureNote] = useState<string | null>(null);
  const [telemetry, setTelemetry] = useState<TelemetryData | null>(null);
  const [analyzing, setAnalyzing] = useState(false);
  const [lastAnalysis, setLastAnalysis] = useState<string | null>(null);
  const [lastHash, setLastHash] = useState<string | null>(null);
  const [sceneStatus, setSceneStatus] = useState<'live' | 'static'>('live');
  const [prompt, setPrompt] = useState(initialPrompt);
  const [uploadPreview, setUploadPreview] = useState<string | null>(null);
  const [uploadBase64, setUploadBase64] = useState<string | null>(null);
  const [uploadError, setUploadError] = useState<string | null>(null);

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

  // Poll sensor telemetry through the authenticated client (cookie or bearer).
  useEffect(() => {
    if (!isOpen) return;
    let active = true;

    const fetchTelemetry = async () => {
      try {
        const data = await client.getTelemetry();
        if (active) {
          setTelemetry({
            temperature: data.temperature,
            temp: data.temperature,
            humidity: data.humidity,
            hum: data.humidity,
            light: data.light,
            lux: data.light,
            pressure: data.pressure,
            color_hex: data.color_hex,
            robot_state: data.robot_state,
          });
        }
      } catch {
        // Keep the last reading; an unreachable core is not a fatal HUD error.
      }
    };

    void fetchTelemetry();
    const interval = setInterval(fetchTelemetry, 3000);
    return () => {
      active = false;
      clearInterval(interval);
    };
  }, [isOpen, client]);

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

  /** Send one captured/uploaded frame through the authenticated vision path. */
  const submitAnalysis = useCallback(
    async (imageBase64: string) => {
      const data: VisionAnalyzeResult = await client.analyzeVision({
        imageBase64,
        prompt,
        includeTelemetry: true,
      });
      const description = data.description || '';
      if (!description) {
        throw new Error('Vision analysis returned no description');
      }
      setLastAnalysis(description);
      onAnalyze?.({
        description,
        imageBase64,
        telemetry: (data.telemetry as TelemetryData | null) ?? null,
      });
    },
    [client, prompt, onAnalyze],
  );

  const captureCameraFrame = (): string | null => {
    if (!videoRef.current || !isStreaming) return null;
    const frame = cameraServiceRef.current?.captureFrame(videoRef.current);
    if (!frame) return null;
    try {
      const currentHash = computeDHash(videoRef.current);
      if (shouldSkipInference(lastHash, currentHash)) {
        setSceneStatus('static');
      }
      setLastHash(currentHash);
    } catch {
      // Hashing is advisory; the frame is still valid.
    }
    return frame.base64 || null;
  };

  // Frame Capture and Vision Analysis
  const handleSnapAndAnalyze = async () => {
    if (analyzing) return;
    setAnalyzing(true);
    setCaptureNote(null);
    try {
      let b64 = captureCameraFrame();

      if (!b64) {
        // Screen capture fallback. Failures are explicit: never submit a blank
        // placeholder frame as if it were a real screen.
        try {
          const screenData = await captureScreen();
          b64 = stripDataUrlPrefix(screenData);
        } catch {
          setCaptureNote('Screen capture unavailable');
          setLastAnalysis('Error: Screen capture unavailable');
          return;
        }
      }

      if (!b64) {
        setLastAnalysis('Error: No image captured');
        return;
      }

      await submitAnalysis(b64);
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err);
      setLastAnalysis(`Error: ${msg}`);
    } finally {
      setAnalyzing(false);
    }
  };

  const handleUploadChange = async (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    // Allow re-selecting the same file later.
    event.target.value = '';
    if (!file) return;

    if (!isSupportedImageFile(file)) {
      setUploadError('Please choose an image file');
      return;
    }
    if (file.size > MAX_UPLOAD_BYTES) {
      setUploadError('Image is too large (max 8 MB)');
      return;
    }

    try {
      const dataUrl = await readFileAsDataUrl(file);
      setUploadPreview(dataUrl);
      setUploadBase64(stripDataUrlPrefix(dataUrl));
      setUploadError(null);
      setCaptureNote(null);
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err);
      setUploadError(msg || 'Could not read image file');
    }
  };

  const handleAnalyzeUpload = async () => {
    if (!uploadBase64 || analyzing) return;
    setAnalyzing(true);
    try {
      await submitAnalysis(uploadBase64);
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
        {uploadPreview ? (
          // eslint-disable-next-line @next/next/no-img-element
          <img
            data-testid="upload-preview"
            src={uploadPreview}
            alt="Selected upload preview"
            className="w-full h-full object-contain"
          />
        ) : cameraError ? (
          <div className="p-4 text-center">
            <span className="text-2xl mb-1 block">📷</span>
            <p className="text-xs text-amber-300 font-medium">{cameraError}</p>
            <p className="text-[10px] text-white/50 mt-1">Upload an image if the camera is unavailable</p>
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

          <button
            type="button"
            onClick={() => fileInputRef.current?.click()}
            disabled={analyzing}
            className="flex items-center justify-center gap-1.5 py-2 px-3 rounded-xl bg-white/10 hover:bg-white/20 border border-white/20 text-white text-xs font-semibold transition disabled:opacity-50"
          >
            <svg className="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 16v1a3 3 0 003 3h10a3 3 0 003-3v-1M12 4v12m0-12l-4 4m4-4l4 4" />
            </svg>
            <span>Upload image</span>
          </button>
          <input
            ref={fileInputRef}
            type="file"
            accept="image/*"
            aria-label="Upload image"
            data-testid="vision-upload-input"
            onChange={handleUploadChange}
            className="hidden"
          />
        </div>

        {uploadPreview && (
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={handleAnalyzeUpload}
              disabled={analyzing || !uploadBase64}
              className="flex-1 py-1.5 px-3 rounded-lg bg-emerald-600 hover:bg-emerald-700 text-white text-[11px] font-semibold transition disabled:opacity-50"
            >
              Analyze uploaded image
            </button>
            <button
              type="button"
              onClick={() => {
                setUploadPreview(null);
                setUploadBase64(null);
                setUploadError(null);
              }}
              className="py-1.5 px-3 rounded-lg bg-white/10 hover:bg-white/20 border border-white/20 text-white text-[11px] transition"
            >
              Clear
            </button>
          </div>
        )}

        {uploadError && (
          <p className="text-[10px] text-amber-300" role="alert">
            {uploadError}
          </p>
        )}

        {captureNote && (
          <p className="text-[10px] text-amber-300" role="status">
            {captureNote}
          </p>
        )}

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
