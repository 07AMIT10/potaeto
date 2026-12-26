'use client';

import React, { useEffect, useRef, useState, useCallback, useMemo } from 'react';
import { CameraService, listVideoDevices, type VideoDevice } from '@/modules/hardware/lib/vision/camera';
import { computeDHash, shouldSkipInference, hammingDistance } from '@/modules/hardware/lib/vision/phash';
import { captureScreen } from '@/modules/hardware/lib/vision/screen';
import {
  MAX_UPLOAD_BYTES,
  createUploadPreview,
  formatFileSize,
  isSupportedImageFile,
  stripDataUrlPrefix,
  type UploadPreview,
} from '@/modules/hardware/lib/vision/image';
import { CoreClient } from '@/lib/core/client';
import type { VisionAnalyzeResult } from '@/lib/core/types';
import { useAppVisibility } from '@/lib/platform/useAppVisibility';
import { memMark } from '@/lib/perf/mem-markers';

import {
  VISION_UPLOAD_PENDING_KEY,
  clearUploadPending,
  isUploadPending,
  markUploadPending,
} from '@/modules/hardware/lib/vision/upload-breadcrumb';

/** Survives a WebView renderer kill so the next mount can explain the failure. */
export { VISION_UPLOAD_PENDING_KEY };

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
  const uploadOpRef = useRef(0);
  const uploadSelectionRef = useRef(0);

  const { hidden } = useAppVisibility();
  const [cameraResumeToken, setCameraResumeToken] = useState(0);

  const client = useMemo(() => new CoreClient(coreBaseUrl), [coreBaseUrl]);

  const [devices, setDevices] = useState<VideoDevice[]>([]);
  const [selectedDeviceId, setSelectedDeviceId] = useState<string>('');
  const [isStreaming, setIsStreaming] = useState(false);
  const [cameraError, setCameraError] = useState<string | null>(null);
  const [captureNote, setCaptureNote] = useState<string | null>(null);
  const [telemetry, setTelemetry] = useState<TelemetryData | null>(null);
  const [analyzing, setAnalyzing] = useState(false);
  const [lastAnalysis, setLastAnalysis] = useState<string | null>(null);
  const lastHashRef = useRef<string | null>(null);
  const [sceneStatus, setSceneStatus] = useState<'live' | 'static'>('live');
  const [prompt, setPrompt] = useState(initialPrompt);
  const [uploadFile, setUploadFile] = useState<File | null>(null);
  const [uploadPreview, setUploadPreview] = useState<UploadPreview | null>(null);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [uploadInterrupted, setUploadInterrupted] = useState(false);

  const busy = analyzing;

  // Initialize camera service singleton
  if (!cameraServiceRef.current) {
    cameraServiceRef.current = new CameraService();
  }

  /** Drop the preview thumbnail; the selected File remains until cleared. */
  const releasePreview = useCallback(() => {
    setUploadPreview(null);
  }, []);

  /** Stop the live camera stream and detach it from the <video>. */
  const stopCamera = useCallback(() => {
    cameraServiceRef.current?.stop();
    if (videoRef.current?.srcObject) {
      videoRef.current.srcObject = null;
    }
    memMark('cam', 'stop');
    setIsStreaming(false);
  }, []);

  /** Drop the selected file and its preview (keeps any visible error). */
  const releaseSelectedUpload = useCallback(() => {
    releasePreview();
    setUploadFile(null);
  }, [releasePreview]);

  const clearUpload = useCallback(() => {
    releaseSelectedUpload();
    setUploadError(null);
    clearUploadPending();
  }, [releaseSelectedUpload]);

  // A pending flag means the renderer died while the picker was open.
  useEffect(() => {
    if (!isOpen) return;
    if (isUploadPending()) setUploadInterrupted(true);
  }, [isOpen]);

  // Closing the HUD must not keep the selected file or its object URL alive.
  useEffect(() => {
    if (isOpen) return;
    uploadOpRef.current += 1;
    uploadSelectionRef.current += 1;
    releaseSelectedUpload();
    setUploadError(null);
    setUploadInterrupted(false);
    setAnalyzing(false);
  }, [isOpen, releaseSelectedUpload]);

  // Belt-and-braces cleanup for a full unmount.
  useEffect(() => {
    return () => {
      uploadOpRef.current += 1;
      uploadSelectionRef.current += 1;
    };
  }, []);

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

  // Start camera stream when open, visible, and no upload replaces the view.
  useEffect(() => {
    if (!isOpen || hidden || uploadFile) {
      stopCamera();
      return;
    }

    let isCancelled = false;
    let attachedVideo: HTMLVideoElement | null = null;
    const startCam = async () => {
      try {
        setCameraError(null);
        const stream = await cameraServiceRef.current?.start({
          deviceId: selectedDeviceId || undefined,
        });
        if (isCancelled) {
          // The HUD closed, hid, or an upload replaced the view while
          // getUserMedia was pending: release the stream ourselves.
          stream?.getTracks().forEach((track) => track.stop());
          return;
        }
        if (videoRef.current && stream) {
          for (const track of stream.getTracks()) {
            track.onended = () => stopCamera();
            track.onmute = () => setIsStreaming(false);
            // Android WebView can mute the track while the app is covered and
            // leave the element paused on return; nudge playback when it lifts.
            track.onunmute = () => {
              void videoRef.current?.play().catch(() => {});
            };
          }
          const video = videoRef.current;
          attachedVideo = video;
          video.srcObject = stream;
          memMark('cam', 'start');
          // A fresh stream gets a fresh activity baseline instead of comparing
          // against the previous camera session's last frame.
          lastHashRef.current = null;
          // `isStreaming` is claimed by the element's `playing` event (or by a
          // successful play with a decoded frame), never by getUserMedia alone:
          // a blocked autoplay would otherwise look like a live frozen frame.
          try {
            await video.play();
            if (
              !isCancelled &&
              video.readyState >= 2 &&
              !video.paused
            ) {
              setIsStreaming(true);
              memMark('cam', 'first-frame');
            }
          } catch {
            // Autoplay can be blocked; stay "off" until playback really starts.
          }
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
      stopCamera();
      // React detaches refs before passive cleanup on unmount, so detach the
      // element captured while it was still live.
      if (attachedVideo) attachedVideo.srcObject = null;
    };
  }, [isOpen, selectedDeviceId, hidden, uploadFile, cameraResumeToken, stopCamera]);

  // The system picker may be cancelled without a visibilitychange event; in
  // that case the viewfinder would stay black, so focus is a resume fallback.
  useEffect(() => {
    if (!isOpen) return;
    const onFocus = () => setCameraResumeToken((value) => value + 1);
    window.addEventListener('focus', onFocus);
    return () => window.removeEventListener('focus', onFocus);
  }, [isOpen]);

  // Drop the decoded preview while the app is hidden. The File stays selected
  // so the upload is still there when the user comes back.
  useEffect(() => {
    if (!isOpen || !hidden) return;
    releasePreview();
  }, [isOpen, hidden, releasePreview]);

  // Receive point for the (P2) native trim bridge. Until that exists only a
  // test or a devtools call can dispatch this event; receiving it must still
  // release the biggest JS-held surfaces immediately.
  useEffect(() => {
    const onTrim = (event: Event) => {
      const level =
        (event as CustomEvent<{ level?: string }>).detail?.level ?? 'unknown';
      memMark('trim', level);
      stopCamera();
      releasePreview();
    };
    window.addEventListener('potaeto:trim', onTrim);
    return () => window.removeEventListener('potaeto:trim', onTrim);
  }, [stopCamera, releasePreview]);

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

  // Periodic perceptual hash check to monitor scene activity. STATIC only
  // means consecutive decoded frames are perceptually identical (dHash), not
  // that the camera is dead: a fixed phone on a still scene reads STATIC.
  useEffect(() => {
    if (!isOpen || !isStreaming || !videoRef.current) return;
    const interval = setInterval(() => {
      const video = videoRef.current;
      if (!video || video.paused || video.readyState < 2) return;
      if (!video.videoWidth || !video.videoHeight) return;
      try {
        const hash = computeDHash(video);
        const previous = lastHashRef.current;
        if (previous) {
          setSceneStatus(
            hammingDistance(previous, hash) < 8 ? 'static' : 'live'
          );
        }
        lastHashRef.current = hash;
      } catch {
        // Ignore frame read failures
      }
    }, 1500);

    return () => clearInterval(interval);
  }, [isOpen, isStreaming]);

  /**
   * Apply one successful analysis to local state and the composer.
   *
   * Both the camera (base64 JSON) and upload (multipart) paths land here so
   * the result shape, breadcrumb clearing, and error behavior stay identical.
   */
  const applyAnalysis = useCallback(
    (data: VisionAnalyzeResult, imageBase64: string) => {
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
      // The picker round-trip completed and the analysis succeeded, so a
      // renderer-kill hint is no longer useful.
      clearUploadPending();
    },
    [onAnalyze],
  );

  /** Send one captured frame through the authenticated vision path. */
  const submitAnalysis = useCallback(
    async (imageBase64: string) => {
      memMark('analyze', 'start');
      try {
        const data: VisionAnalyzeResult = await client.analyzeVision({
          imageBase64,
          prompt,
          includeTelemetry: true,
        });
        applyAnalysis(data, imageBase64);
      } finally {
        memMark('analyze', 'end');
      }
    },
    [client, prompt, applyAnalysis],
  );

  /**
   * Upload the selected File for server-side analysis.
   *
   * The renderer only ever held the bounded preview thumbnail; the full-size
   * pixels go straight from the picker's File to the network request, so a
   * 48 MP photo never becomes an ImageBitmap or base64 string in JS.
   */
  const submitUploadAnalysis = useCallback(
    async (file: File) => {
      memMark('analyze', 'start');
      try {
        const data = await client.analyzeVisionFile(file, {
          prompt,
          includeTelemetry: true,
        });
        applyAnalysis(data, '');
      } finally {
        memMark('analyze', 'end');
      }
    },
    [client, prompt, applyAnalysis],
  );

  const captureCameraFrame = (): string | null => {
    if (!videoRef.current || !isStreaming) return null;
    const frame = cameraServiceRef.current?.captureFrame(videoRef.current);
    if (!frame) return null;
    try {
      const currentHash = computeDHash(videoRef.current);
      if (shouldSkipInference(lastHashRef.current, currentHash)) {
        setSceneStatus('static');
      }
      lastHashRef.current = currentHash;
    } catch {
      // Hashing is advisory; the frame is still valid.
    }
    return frame.base64 || null;
  };

  // Frame Capture and Vision Analysis
  const handleSnapAndAnalyze = async () => {
    if (busy) return;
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
    // Allow re-selecting the same file later and clear the restart hint now
    // that the picker returned.
    event.target.value = '';
    clearUploadPending();
    setUploadInterrupted(false);
    if (!file) return;

    const selection = uploadSelectionRef.current + 1;
    uploadSelectionRef.current = selection;

    // Any new selection replaces the previous one.
    releaseSelectedUpload();

    if (!isSupportedImageFile(file)) {
      setUploadError('Please choose an image file');
      return;
    }
    if (file.size > MAX_UPLOAD_BYTES) {
      setUploadError('Image is too large (max 8 MB)');
      return;
    }

    let preview: UploadPreview | null = null;
    memMark('preview:decode', 'start');
    try {
      preview = await createUploadPreview(file);
    } catch {
      preview = null;
    }

    if (uploadSelectionRef.current !== selection) return;

    const previewBytes =
      preview?.kind === 'image'
        ? Math.ceil((stripDataUrlPrefix(preview.src).length * 3) / 4)
        : 0;
    memMark('preview:decode:end', previewBytes);

    setUploadPreview(preview);
    setUploadFile(file);
    setUploadError(null);
    setCaptureNote(null);
  };

  const handleAnalyzeUpload = async () => {
    const file = uploadFile;
    if (!file || busy) return;

    const op = uploadOpRef.current + 1;
    uploadOpRef.current = op;
    setUploadError(null);
    // Keep the bounded preview visible while the server analyzes; the file is
    // streamed as multipart, never decoded or re-encoded here.
    setAnalyzing(true);

    try {
      await submitUploadAnalysis(file);
    } catch (err: unknown) {
      if (uploadOpRef.current !== op) return;
      const msg = err instanceof Error ? err.message : String(err);
      setUploadError(msg || 'Could not analyze image');
      setLastAnalysis(`Error: ${msg}`);
    } finally {
      if (uploadOpRef.current === op) {
        setAnalyzing(false);
        // The File and its preview do not outlive the analysis.
        releaseSelectedUpload();
      }
    }
  };

  const openUploadPicker = () => {
    // The preview and camera are not needed while the system picker owns the
    // screen, and holding them through a background transition is what pushes
    // the WebView toward a renderer kill.
    releasePreview();
    stopCamera();
    // Best-effort breadcrumb for the next launch if the renderer is killed
    // while the system picker is in the foreground. This cannot prevent the
    // OS from killing the process.
    markUploadPending();
    fileInputRef.current?.click();
  };

  const handleClose = () => {
    clearUploadPending();
    setUploadInterrupted(false);
    clearUpload();
    onClose();
  };

  if (!isOpen) return null;

  const tempVal = telemetry?.temp ?? telemetry?.temperature;
  const lightVal = telemetry?.light ?? telemetry?.lux;
  const humVal = telemetry?.hum ?? telemetry?.humidity;

  return (
    <div
      ref={containerRef}
      data-testid="vision-companion-hud"
      className="fixed bottom-24 right-4 z-50 w-80 sm:w-96 rounded-2xl overflow-hidden shadow-2xl bg-black/85 dark:bg-black/90 sm:bg-black/60 sm:dark:bg-black/75 sm:backdrop-blur-xl border border-white/20 dark:border-white/10 text-white transition-all duration-300 animate-fade-in"
      style={{ minHeight: '340px' }}
    >
      {/* Top HUD Header */}
      <div
        data-testid="hud-header"
        className="flex items-center justify-between gap-2 px-3.5 py-2.5 border-b border-white/10 bg-white/5 sm:backdrop-blur-md"
      >
        <div className="flex min-w-0 flex-1 items-center gap-2">
          <span
            data-testid="hud-camera-status"
            role="img"
            aria-label={isStreaming ? 'Camera live' : 'Camera off'}
            className="flex h-2.5 w-2.5 shrink-0 rounded-full bg-emerald-400 animate-pulse"
          />
          <span
            data-testid="vision-hud-title"
            title="Vision HUD"
            className="min-w-0 truncate text-xs font-bold tracking-wider uppercase text-potato-300"
          >
            Vision HUD
          </span>
          <span
            data-testid="hud-scene-status"
            title="Scene activity from perceptual hashing. STATIC means consecutive frames look identical, not that the camera is off."
            className={`shrink-0 text-[10px] px-1.5 py-0.5 rounded-full font-mono uppercase ${
              sceneStatus === 'static'
                ? 'bg-amber-500/20 text-amber-300 border border-amber-500/30'
                : 'bg-emerald-500/20 text-emerald-300 border border-emerald-500/30'
            }`}
          >
            {sceneStatus}
          </span>
        </div>

        <div className="flex shrink-0 items-center gap-1.5">
          <button
            type="button"
            onClick={handleClose}
            aria-label="Close Vision HUD"
            className="shrink-0 p-1 rounded-full hover:bg-white/10 text-white/70 hover:text-white transition-colors"
          >
            <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" />
            </svg>
          </button>
        </div>
      </div>

      {/* Camera selector: its own row so it cannot squeeze the header title. */}
      {devices.length > 1 && (
        <div className="flex items-center gap-2 px-3.5 py-1.5 border-b border-white/10 bg-white/[0.03]">
          <label
            htmlFor="hud-camera-select"
            className="shrink-0 text-[10px] font-medium uppercase tracking-wider text-white/50"
          >
            Camera
          </label>
          <select
            id="hud-camera-select"
            data-testid="hud-camera-select"
            value={selectedDeviceId}
            onChange={(e) => setSelectedDeviceId(e.target.value)}
            className="min-w-0 flex-1 text-[10px] bg-black/40 border border-white/20 rounded px-1.5 py-0.5 text-white/90 outline-none"
            aria-label="Select camera device"
          >
            {devices.map((d) => (
              <option key={d.deviceId} value={d.deviceId} className="bg-neutral-900 text-white">
                {d.label}
              </option>
            ))}
          </select>
        </div>
      )}

      {/* Viewfinder Stage */}
      <div className="relative aspect-video w-full bg-neutral-950 flex items-center justify-center overflow-hidden">
        {uploadPreview?.kind === 'image' ? (
          // eslint-disable-next-line @next/next/no-img-element
          <img
            data-testid="upload-preview"
            src={uploadPreview.src}
            alt="Selected upload preview"
            className="w-full h-full object-contain"
          />
        ) : uploadPreview?.kind === 'fallback' && uploadFile ? (
          <div data-testid="upload-preview-fallback" className="p-4 text-center">
            <p className="text-xs text-white/90 break-all">{uploadFile.name}</p>
            <p className="text-[10px] text-white/50 mt-1">{formatFileSize(uploadFile.size)}</p>
          </div>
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
            onPlaying={() => {
              setIsStreaming(true);
              memMark('cam', 'first-frame');
            }}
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
            <span data-testid="hud-badge-temp" className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-mono font-medium bg-black/75 sm:bg-black/60 sm:backdrop-blur-md border border-white/20 text-orange-200">
              🌡️ {typeof tempVal === 'number' ? tempVal.toFixed(1) : tempVal}°C
            </span>
          )}
          {lightVal !== undefined && lightVal !== null && (
            <span data-testid="hud-badge-light" className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-mono font-medium bg-black/75 sm:bg-black/60 sm:backdrop-blur-md border border-white/20 text-yellow-200">
              💡 {lightVal} lx
            </span>
          )}
          {humVal !== undefined && humVal !== null && (
            <span data-testid="hud-badge-hum" className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-mono font-medium bg-black/75 sm:bg-black/60 sm:backdrop-blur-md border border-white/20 text-sky-200">
              💧 {typeof humVal === 'number' ? humVal.toFixed(0) : humVal}%
            </span>
          )}
          {telemetry?.robot_state && (
            <span data-testid="hud-badge-state" className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-mono font-medium bg-black/75 sm:bg-black/60 sm:backdrop-blur-md border border-white/20 text-purple-200">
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
            disabled={busy}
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
            onClick={openUploadPicker}
            disabled={busy}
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

        {uploadInterrupted && (
          <p className="text-[10px] text-amber-300/90 leading-snug" role="status">
            Upload was interrupted. Please choose the image again.
          </p>
        )}

        {uploadFile && (
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={handleAnalyzeUpload}
              disabled={busy || !uploadFile}
              className="flex-1 py-1.5 px-3 rounded-lg bg-emerald-600 hover:bg-emerald-700 text-white text-[11px] font-semibold transition disabled:opacity-50"
            >
              {analyzing ? 'Analyzing…' : 'Analyze uploaded image'}
            </button>
            <button
              type="button"
              onClick={clearUpload}
              disabled={busy}
              className="py-1.5 px-3 rounded-lg bg-white/10 hover:bg-white/20 border border-white/20 text-white text-[11px] transition disabled:opacity-50"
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
