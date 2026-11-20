/**
 * WebRTC Camera Ingestion and Frame Capture Service.
 *
 * Provides device enumeration, stream lifecycle management,
 * and high-performance video frame extraction for vision analysis.
 */

export interface VideoDevice {
  deviceId: string;
  label: string;
}

export interface FrameCaptureResult {
  dataUrl: string;
  base64: string;
  width: number;
  height: number;
  mimeType: string;
}

/**
 * Viewfinder resolution. The HUD only displays a small preview and analyses at
 * most 1024 px frames, so asking the camera for 720p made every WebView frame
 * texture pay for pixels that were never shown or sent.
 */
export const VIEWFINDER_WIDTH = 640;
export const VIEWFINDER_HEIGHT = 480;

export async function listVideoDevices(): Promise<VideoDevice[]> {
  if (typeof navigator === 'undefined' || !navigator.mediaDevices?.enumerateDevices) {
    return [];
  }
  try {
    const devices = await navigator.mediaDevices.enumerateDevices();
    return devices
      .filter((d) => d.kind === 'videoinput')
      .map((d, idx) => ({
        deviceId: d.deviceId,
        label: d.label || `Camera ${idx + 1}`,
      }));
  } catch (err) {
    console.warn('Failed to enumerate video devices:', err);
    return [];
  }
}

export class CameraService {
  private stream: MediaStream | null = null;
  private currentDeviceId: string | null = null;

  async start(options?: {
    deviceId?: string;
    idealWidth?: number;
    idealHeight?: number;
  }): Promise<MediaStream> {
    this.stop();
    if (typeof navigator === 'undefined' || !navigator.mediaDevices?.getUserMedia) {
      throw new Error('WebRTC getUserMedia is not supported in this environment');
    }
    const constraints: MediaStreamConstraints = {
      video: {
        deviceId: options?.deviceId ? { exact: options.deviceId } : undefined,
        width: { ideal: options?.idealWidth ?? VIEWFINDER_WIDTH },
        height: { ideal: options?.idealHeight ?? VIEWFINDER_HEIGHT },
      },
      audio: false,
    };
    this.stream = await navigator.mediaDevices.getUserMedia(constraints);
    this.currentDeviceId = options?.deviceId || null;
    return this.stream;
  }

  stop(): void {
    if (this.stream) {
      for (const track of this.stream.getTracks()) {
        track.stop();
      }
      this.stream = null;
    }
    this.currentDeviceId = null;
  }

  getStream(): MediaStream | null {
    return this.stream;
  }

  isActive(): boolean {
    return Boolean(this.stream && this.stream.active);
  }

  getCurrentDeviceId(): string | null {
    return this.currentDeviceId;
  }

  captureFrame(
    video: HTMLVideoElement,
    options?: {
      maxWidth?: number;
      maxHeight?: number;
      format?: string;
      quality?: number;
    }
  ): FrameCaptureResult | null {
    if (!video || !video.videoWidth || !video.videoHeight) {
      return null;
    }
    const srcW = video.videoWidth;
    const srcH = video.videoHeight;
    const maxW = options?.maxWidth ?? 1024;
    const maxH = options?.maxHeight ?? 1024;

    let targetW = srcW;
    let targetH = srcH;
    if (targetW > maxW || targetH > maxH) {
      const scale = Math.min(maxW / targetW, maxH / targetH);
      targetW = Math.round(targetW * scale);
      targetH = Math.round(targetH * scale);
    }

    if (typeof document === 'undefined') return null;

    const canvas = document.createElement('canvas');
    canvas.width = targetW;
    canvas.height = targetH;
    const ctx = canvas.getContext('2d');
    if (!ctx) return null;

    ctx.drawImage(video, 0, 0, targetW, targetH);
    const mimeType = options?.format ?? 'image/jpeg';
    const quality = options?.quality ?? 0.85;
    const dataUrl = canvas.toDataURL(mimeType, quality);
    const base64 = dataUrl.includes(',') ? dataUrl.split(',')[1] : dataUrl;

    return {
      dataUrl,
      base64,
      width: targetW,
      height: targetH,
      mimeType,
    };
  }
}
