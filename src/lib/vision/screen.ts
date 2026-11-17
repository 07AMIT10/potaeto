/**
 * Native and Web Screen Capture Utility.
 *
 * Invokes native Rust Tauri command `capture_screen` on desktop,
 * and falls back to WebRTC `getDisplayMedia` in standard browser environments.
 */

import { isTauri } from '@/lib/native/platform';

export async function captureScreen(): Promise<string> {
  // Desktop Tauri environment
  if (isTauri()) {
    try {
      const { invoke } = await import('@tauri-apps/api/core');
      const base64Data = await invoke<string>('capture_screen');
      if (base64Data) {
        return base64Data;
      }
    } catch (err) {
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
      await new Promise<void>((resolve) => {
        video.onloadedmetadata = () => {
          video.play().then(() => resolve()).catch(() => resolve());
        };
      });

      const canvas = document.createElement('canvas');
      canvas.width = video.videoWidth || 1280;
      canvas.height = video.videoHeight || 720;
      const ctx = canvas.getContext('2d');
      if (ctx) {
        ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
        return canvas.toDataURL('image/png');
      }
    } catch (err) {
      console.warn('Web getDisplayMedia screen capture failed:', err);
    } finally {
      if (stream) {
        for (const track of stream.getTracks()) {
          track.stop();
        }
      }
    }
  }

  // Final fallback: blank 1x1 test image
  return 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=';
}
