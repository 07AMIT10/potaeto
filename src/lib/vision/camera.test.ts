import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { CameraService, listVideoDevices } from './camera';

describe('listVideoDevices', () => {
  const originalMediaDevices = Object.getOwnPropertyDescriptor(navigator, 'mediaDevices');

  afterEach(() => {
    if (originalMediaDevices) {
      Object.defineProperty(navigator, 'mediaDevices', originalMediaDevices);
    } else {
      // @ts-expect-error test cleanup of an optional browser API
      delete navigator.mediaDevices;
    }
    vi.restoreAllMocks();
  });

  it('returns an empty list when mediaDevices is unavailable', async () => {
    Object.defineProperty(navigator, 'mediaDevices', {
      value: undefined,
      configurable: true,
    });
    await expect(listVideoDevices()).resolves.toEqual([]);
  });

  it('lists video inputs and labels unlabeled devices', async () => {
    Object.defineProperty(navigator, 'mediaDevices', {
      value: {
        enumerateDevices: vi.fn().mockResolvedValue([
          { kind: 'videoinput', deviceId: 'cam-1', label: 'Webcam' },
          { kind: 'audioinput', deviceId: 'mic-1', label: 'Microphone' },
          { kind: 'videoinput', deviceId: 'cam-2', label: '' },
        ]),
      },
      configurable: true,
    });

    await expect(listVideoDevices()).resolves.toEqual([
      { deviceId: 'cam-1', label: 'Webcam' },
      { deviceId: 'cam-2', label: 'Camera 2' },
    ]);
  });

  it('returns an empty list when enumeration throws', async () => {
    Object.defineProperty(navigator, 'mediaDevices', {
      value: {
        enumerateDevices: vi.fn().mockRejectedValue(new Error('denied')),
      },
      configurable: true,
    });
    await expect(listVideoDevices()).resolves.toEqual([]);
  });
});

describe('CameraService', () => {
  const originalMediaDevices = Object.getOwnPropertyDescriptor(navigator, 'mediaDevices');

  beforeEach(() => {
    vi.restoreAllMocks();
  });

  afterEach(() => {
    if (originalMediaDevices) {
      Object.defineProperty(navigator, 'mediaDevices', originalMediaDevices);
    } else {
      // @ts-expect-error test cleanup of an optional browser API
      delete navigator.mediaDevices;
    }
    vi.restoreAllMocks();
  });

  it('throws a clear error when getUserMedia is unsupported', async () => {
    Object.defineProperty(navigator, 'mediaDevices', {
      value: undefined,
      configurable: true,
    });
    await expect(new CameraService().start()).rejects.toThrow(
      /getUserMedia is not supported/i,
    );
  });

  it('starts a stream, reports activity, and stops every track', async () => {
    const track = { stop: vi.fn() };
    const stream = {
      active: true,
      getTracks: () => [track],
    } as unknown as MediaStream;
    const getUserMedia = vi.fn().mockResolvedValue(stream);
    Object.defineProperty(navigator, 'mediaDevices', {
      value: { getUserMedia },
      configurable: true,
    });

    const service = new CameraService();
    await expect(service.start({ deviceId: 'cam-1' })).resolves.toBe(stream);
    expect(getUserMedia).toHaveBeenCalledWith(
      expect.objectContaining({
        audio: false,
        video: expect.objectContaining({
          deviceId: { exact: 'cam-1' },
        }),
      }),
    );
    expect(service.isActive()).toBe(true);
    expect(service.getStream()).toBe(stream);
    expect(service.getCurrentDeviceId()).toBe('cam-1');

    service.stop();
    expect(track.stop).toHaveBeenCalledTimes(1);
    expect(service.isActive()).toBe(false);
    expect(service.getStream()).toBeNull();
  });

  it('requests a 640x480 viewfinder by default', async () => {
    const stream = { active: true, getTracks: () => [] } as unknown as MediaStream;
    const getUserMedia = vi.fn().mockResolvedValue(stream);
    Object.defineProperty(navigator, 'mediaDevices', {
      value: { getUserMedia },
      configurable: true,
    });

    await new CameraService().start();

    expect(getUserMedia).toHaveBeenCalledWith(
      expect.objectContaining({
        video: expect.objectContaining({
          width: { ideal: 640 },
          height: { ideal: 480 },
        }),
      }),
    );
  });

  it('still honours explicit ideal dimensions', async () => {
    const stream = { active: true, getTracks: () => [] } as unknown as MediaStream;
    const getUserMedia = vi.fn().mockResolvedValue(stream);
    Object.defineProperty(navigator, 'mediaDevices', {
      value: { getUserMedia },
      configurable: true,
    });

    await new CameraService().start({ idealWidth: 1920, idealHeight: 1080 });

    expect(getUserMedia).toHaveBeenCalledWith(
      expect.objectContaining({
        video: expect.objectContaining({
          width: { ideal: 1920 },
          height: { ideal: 1080 },
        }),
      }),
    );
  });

  it('captureFrame still caps at 1024 px by default', () => {
    const service = new CameraService();
    const video = { videoWidth: 4000, videoHeight: 3000 } as HTMLVideoElement;
    const ctx = { drawImage: vi.fn() };
    const canvas = {
      width: 0,
      height: 0,
      getContext: () => ctx,
      toDataURL: vi.fn().mockReturnValue('data:image/jpeg;base64,FRAME'),
    };
    vi.spyOn(document, 'createElement').mockReturnValue(
      canvas as unknown as HTMLElement,
    );

    const result = service.captureFrame(video);
    expect(result?.width).toBe(1024);
    expect(result?.height).toBe(768);
  });


  it('captureFrame returns null when the video has no dimensions', () => {
    const service = new CameraService();
    const video = { videoWidth: 0, videoHeight: 0 } as HTMLVideoElement;
    expect(service.captureFrame(video)).toBeNull();
  });

  it('captureFrame returns null when the canvas context is unavailable', () => {
    const service = new CameraService();
    const video = { videoWidth: 640, videoHeight: 480 } as HTMLVideoElement;
    vi.spyOn(document, 'createElement').mockReturnValue({
      width: 0,
      height: 0,
      getContext: () => null,
    } as unknown as HTMLElement);
    expect(service.captureFrame(video)).toBeNull();
  });

  it('captureFrame downsamples and returns base64 without the data prefix', () => {
    const service = new CameraService();
    const video = { videoWidth: 2048, videoHeight: 1024 } as HTMLVideoElement;
    const ctx = { drawImage: vi.fn() };
    const canvas = {
      width: 0,
      height: 0,
      getContext: () => ctx,
      toDataURL: vi.fn().mockReturnValue('data:image/jpeg;base64,FRAME'),
    };
    vi.spyOn(document, 'createElement').mockReturnValue(
      canvas as unknown as HTMLElement,
    );

    const result = service.captureFrame(video, { maxWidth: 1024, maxHeight: 1024 });
    expect(result).not.toBeNull();
    expect(result?.base64).toBe('FRAME');
    expect(result?.width).toBe(1024);
    expect(result?.height).toBe(512);
    expect(canvas.width).toBe(1024);
    expect(canvas.height).toBe(512);
    expect(ctx.drawImage).toHaveBeenCalledWith(video, 0, 0, 1024, 512);
  });
});
