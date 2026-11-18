import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { captureScreen, ScreenCaptureUnavailableError } from './screen';

vi.mock('@/lib/native/platform', () => ({
  isTauri: vi.fn(() => false),
}));

function makeFakeVideo() {
  const video: Record<string, unknown> = {
    videoWidth: 800,
    videoHeight: 600,
    play: vi.fn().mockResolvedValue(undefined),
  };
  Object.defineProperty(video, 'srcObject', { set: () => {}, configurable: true });
  Object.defineProperty(video, 'onloadedmetadata', {
    set: (callback: () => void) => setTimeout(callback, 0),
    configurable: true,
  });
  Object.defineProperty(video, 'onerror', { set: () => {}, configurable: true });
  return video;
}

describe('captureScreen', () => {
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

  it('rejects explicitly when screen capture is unsupported', async () => {
    Object.defineProperty(navigator, 'mediaDevices', {
      value: undefined,
      configurable: true,
    });
    await expect(captureScreen()).rejects.toBeInstanceOf(
      ScreenCaptureUnavailableError,
    );
    await expect(captureScreen()).rejects.toThrow('Screen capture unavailable');
  });

  it('rejects explicitly when the user denies getDisplayMedia', async () => {
    Object.defineProperty(navigator, 'mediaDevices', {
      value: {
        getDisplayMedia: vi.fn().mockRejectedValue(new Error('Permission denied')),
      },
      configurable: true,
    });
    await expect(captureScreen()).rejects.toBeInstanceOf(
      ScreenCaptureUnavailableError,
    );
  });

  it('rejects explicitly when no 2D context is available', async () => {
    const track = { stop: vi.fn() };
    const stream = { getTracks: () => [track] } as unknown as MediaStream;
    Object.defineProperty(navigator, 'mediaDevices', {
      value: { getDisplayMedia: vi.fn().mockResolvedValue(stream) },
      configurable: true,
    });
    vi.spyOn(document, 'createElement').mockImplementation((tag: string) => {
      if (tag === 'video') return makeFakeVideo() as unknown as HTMLElement;
      return {
        width: 0,
        height: 0,
        getContext: () => null,
      } as unknown as HTMLElement;
    });

    await expect(captureScreen()).rejects.toBeInstanceOf(
      ScreenCaptureUnavailableError,
    );
    expect(track.stop).toHaveBeenCalledTimes(1);
  });

  it('returns a PNG data URL and stops the capture tracks', async () => {
    const track = { stop: vi.fn() };
    const stream = { getTracks: () => [track] } as unknown as MediaStream;
    const getDisplayMedia = vi.fn().mockResolvedValue(stream);
    Object.defineProperty(navigator, 'mediaDevices', {
      value: { getDisplayMedia },
      configurable: true,
    });
    const ctx = { drawImage: vi.fn() };
    const canvas = {
      width: 0,
      height: 0,
      getContext: () => ctx,
      toDataURL: vi.fn().mockReturnValue('data:image/png;base64,U0NSRUVO'),
    };
    vi.spyOn(document, 'createElement').mockImplementation((tag: string) => {
      if (tag === 'video') return makeFakeVideo() as unknown as HTMLElement;
      return canvas as unknown as HTMLElement;
    });

    await expect(captureScreen()).resolves.toBe(
      'data:image/png;base64,U0NSRUVO',
    );
    expect(getDisplayMedia).toHaveBeenCalledWith(
      expect.objectContaining({ audio: false }),
    );
    expect(canvas.width).toBe(800);
    expect(canvas.height).toBe(600);
    expect(ctx.drawImage).toHaveBeenCalled();
    expect(track.stop).toHaveBeenCalledTimes(1);
  });
});
