/**
 * Native and Web Screen Capture Utility.
 *
 * Invokes native Rust Tauri command `capture_screen` on desktop,
 * and falls back to WebRTC `getDisplayMedia` in standard browser environments.
 *
 * Capture failures are explicit: callers get a rejection they can surface to
 * the user, never a blank placeholder frame that looks like a real capture.
 */

import { isTauri } from '@/lib/native/platform';

export class ScreenCaptureUnavailableError extends Error {
  constructor(message = 'Screen capture unavailable') {
    super(message);
    this.name = 'ScreenCaptureUnavailableError';
  }
}

export async function captureScreen(): Promise<string> {
  // Desktop Tauri environment
  if (isTauri()) {
    try {
      const { invoke } = await import('@tauri-apps/api/core');
      const base64Data = await invoke<string>('capture_screen');
      if (base64Data) {
        return base64Data;
      }
      throw new ScreenCaptureUnavailableError();
    } catch (err) {
      if (err instanceof ScreenCaptureUnavailableError) {
        throw err;
      }
      console.warn('Tauri native screen capture failed, falling back to WebRTC:', err);
    }
  }

  // Web environment fallback: navigator.mediaDevices.getDisplayMedia
  if (typeof navigator !== 'undefined' && navigator.mediaDevices?.getDisplayMedia) {
    let stream: MediaStream | null = null;
    try {
      stream = await navigator.mediaDevices.getDisplayMedia({
        video: { displaySurface: 'window' } as MediaTrackConstraints,
        audio: false,
      });

      const video = document.createElement('video');
      video.srcObject = stream;
      await new Promise<void>((resolve, reject) => {
        video.onloadedmetadata = () => {
          video.play().then(() => resolve()).catch(() => reject(
            new ScreenCaptureUnavailableError(),
          ));
        };
        video.onerror = () => reject(new ScreenCaptureUnavailableError());
      });

      const canvas = document.createElement('canvas');
      canvas.width = video.videoWidth || 1280;
      canvas.height = video.videoHeight || 720;
      const ctx = canvas.getContext('2d');
      if (!ctx) {
        throw new ScreenCaptureUnavailableError();
      }
      ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
      return canvas.toDataURL('image/png');
    } catch (err) {
      if (err instanceof ScreenCaptureUnavailableError) {
        throw err;
      }
      console.warn('Web getDisplayMedia screen capture failed:', err);
      throw new ScreenCaptureUnavailableError();
    } finally {
      if (stream) {
        for (const track of stream.getTracks()) {
          track.stop();
        }
      }
    }
  }

  throw new ScreenCaptureUnavailableError();
}
