import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, render, screen, fireEvent, cleanup, waitFor } from '@testing-library/react';
import { VisionCompanionHUD, VISION_UPLOAD_PENDING_KEY } from './VisionCompanionHUD';
import { captureScreen } from '@/modules/hardware/lib/vision/screen';
import { MAX_UPLOAD_BYTES } from '@/modules/hardware/lib/vision/image';
import { CoreClient } from '@/lib/core/client';
import type { VisionAnalyzeResult } from '@/lib/core/types';

vi.mock('@/modules/hardware/lib/vision/screen', () => ({
  captureScreen: vi.fn(),
  ScreenCaptureUnavailableError: class extends Error {},
}));

const imageMocks = vi.hoisted(() => ({ prepareImageForUpload: vi.fn() }));

vi.mock('@/modules/hardware/lib/vision/image', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/modules/hardware/lib/vision/image')>();
  return {
    ...actual,
    // The upload path must stream the File to the core; any call here means a
    // full-resolution decode slipped back into the renderer.
    prepareImageForUpload: imageMocks.prepareImageForUpload,
  };
});

const markerMocks = vi.hoisted(() => ({ memMark: vi.fn() }));

vi.mock('@/lib/perf/mem-markers', () => ({
  memMark: markerMocks.memMark,
}));

type FetchCall = [string, RequestInit | undefined];

function installFetch(options?: {
  telemetry?: Record<string, unknown> | null;
  analyzeResponse?: Record<string, unknown>;
  analyzeOk?: boolean;
  analyzeStatus?: number;
}) {
  const calls: FetchCall[] = [];
  const analyzeResponse = options?.analyzeResponse ?? {
    ok: true,
    description: 'Identified a silver laptop and coffee cup on table',
    telemetry: { temp: 23.8 },
    provider: 'openrouter',
    model: 'test/vision',
    dimensions: {
      original_width: 100,
      original_height: 100,
      processed_width: 100,
      processed_height: 100,
    },
  };
  const fetchMock = vi.fn().mockImplementation(async (url: string, init?: RequestInit) => {
    calls.push([url, init]);
    if (url.includes('/telemetry')) {
      return {
        ok: true,
        status: 200,
        json: async () =>
          options?.telemetry === null
            ? {}
            : options?.telemetry ?? {
                connected: true,
                temperature: 23.8,
                humidity: 45,
                pressure: 1010,
                light: 350,
                accelerometer: null,
                robot_state: 'curious',
              },
      } as Response;
    }
    if (url.includes('/vision/analyze')) {
      const ok = options?.analyzeOk ?? true;
      return {
        ok,
        status: options?.analyzeStatus ?? (ok ? 200 : 503),
        json: async () =>
          ok ? analyzeResponse : { detail: 'Vision analysis is not configured' },
      } as Response;
    }
    return { ok: false, status: 404, json: async () => ({}) } as Response;
  });
  global.fetch = fetchMock as typeof fetch;
  return calls;
}

function makeImageFile(name = 'desk.png') {
  return new File([new Uint8Array([137, 80, 78, 71])], name, { type: 'image/png' });
}

function makeBitmap(width: number, height: number) {
  return {
    width,
    height,
    close: vi.fn(),
  } as unknown as ImageBitmap;
}

const originalMediaDevices = Object.getOwnPropertyDescriptor(navigator, 'mediaDevices');
const originalCreateObjectURL = Object.getOwnPropertyDescriptor(URL, 'createObjectURL');
const originalRevokeObjectURL = Object.getOwnPropertyDescriptor(URL, 'revokeObjectURL');

function installObjectUrlMock() {
  let counter = 0;
  const create = vi.fn(() => `blob:vision-upload-${++counter}`);
  const revoke = vi.fn();
  Object.defineProperty(URL, 'createObjectURL', {
    value: create,
    configurable: true,
    writable: true,
  });
  Object.defineProperty(URL, 'revokeObjectURL', {
    value: revoke,
    configurable: true,
    writable: true,
  });
  return { create, revoke };
}

function installCanvasMock(dataUrl = 'data:image/jpeg;base64,VVBMT0FERUQ=') {
  const drawImage = vi.fn();
  const toDataURL = vi.fn(() => dataUrl);
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({
    drawImage,
  } as unknown as CanvasRenderingContext2D);
  vi.spyOn(HTMLCanvasElement.prototype, 'toDataURL').mockImplementation(toDataURL);
  return { drawImage, toDataURL };
}

function setVisibility(state: DocumentVisibilityState) {
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    get: () => state,
  });
  act(() => {
    document.dispatchEvent(new Event('visibilitychange'));
  });
}

function installCameraMock(devices: MediaDeviceInfo[] = []) {
  const track = {
    stop: vi.fn(),
    onended: null as ((event: Event) => void) | null,
    onmute: null as ((event: Event) => void) | null,
  };
  const stream = {
    active: true,
    getTracks: () => [track],
  } as unknown as MediaStream;
  const getUserMedia = vi.fn().mockResolvedValue(stream);
  const enumerateDevices = vi.fn().mockResolvedValue(devices);
  Object.defineProperty(navigator, 'mediaDevices', {
    configurable: true,
    value: {
      enumerateDevices,
      getUserMedia,
    },
  });
  if (!Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'srcObject')) {
    Object.defineProperty(HTMLMediaElement.prototype, 'srcObject', {
      configurable: true,
      writable: true,
      value: null,
    });
  }
  vi.spyOn(HTMLMediaElement.prototype, 'play').mockResolvedValue(undefined);
  return { track, stream, getUserMedia, enumerateDevices };
}

let createImageBitmapMock: ReturnType<typeof vi.fn>;

describe('VisionCompanionHUD', () => {
  beforeEach(() => {
    cleanup();
    vi.clearAllMocks();
    markerMocks.memMark.mockReset();
    imageMocks.prepareImageForUpload.mockReset();
    localStorage.clear();
    sessionStorage.clear();
    vi.mocked(captureScreen).mockResolvedValue('data:image/png;base64,U0NSRUVO');
    installObjectUrlMock();
    createImageBitmapMock = vi.fn(async (_source, options?: ImageBitmapOptions) =>
      options?.resizeWidth ? makeBitmap(1600, 600) : makeBitmap(3200, 1200),
    );
    vi.stubGlobal('createImageBitmap', createImageBitmapMock);
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    if (originalMediaDevices) {
      Object.defineProperty(navigator, 'mediaDevices', originalMediaDevices);
    } else {
      // @ts-expect-error test cleanup of an optional browser API
      delete navigator.mediaDevices;
    }
    delete (document as { visibilityState?: DocumentVisibilityState }).visibilityState;
    if (originalCreateObjectURL) {
      Object.defineProperty(URL, 'createObjectURL', originalCreateObjectURL);
    } else {
      // @ts-expect-error test cleanup of an optional browser API
      delete URL.createObjectURL;
    }
    if (originalRevokeObjectURL) {
      Object.defineProperty(URL, 'revokeObjectURL', originalRevokeObjectURL);
    } else {
      // @ts-expect-error test cleanup of an optional browser API
      delete URL.revokeObjectURL;
    }
  });

  it('does not render when isOpen is false', () => {
    const { container } = render(
      <VisionCompanionHUD
        isOpen={false}
        onClose={vi.fn()}
      />
    );
    expect(container.firstChild).toBeNull();
  });

  it('renders viewfinder header, controls, upload, and reticle when isOpen is true', () => {
    installFetch();
    render(
      <VisionCompanionHUD
        isOpen={true}
        onClose={vi.fn()}
      />
    );

    expect(screen.getByTestId('vision-companion-hud')).toBeDefined();
    expect(screen.getByText(/Snap & Analyze/i)).toBeDefined();
    expect(screen.getByText(/Upload image/i)).toBeDefined();
    expect(screen.getByLabelText('Upload image')).toBeDefined();
    expect(screen.getByPlaceholderText(/Vision instruction/i)).toBeDefined();
  });

  it('renders the title as Vision HUD without the old Po prefix', () => {
    installFetch();
    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);

    expect(screen.getByTestId('vision-hud-title')).toHaveTextContent(/^Vision HUD$/i);
    expect(screen.queryByText(/Po Vision HUD/i)).toBeNull();
    expect(screen.getByText(/^live$/i)).toBeDefined();
  });

  it('moves the camera selector below the header when multiple cameras exist', async () => {
    installCameraMock([
      { kind: 'videoinput', deviceId: 'cam-front', label: 'Front camera' } as MediaDeviceInfo,
      { kind: 'videoinput', deviceId: 'cam-rear', label: 'Rear camera' } as MediaDeviceInfo,
    ]);
    installFetch();

    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);

    const select = await screen.findByTestId('hud-camera-select');
    const header = screen.getByTestId('hud-header');
    expect(header.contains(select)).toBe(false);
    expect(header).toHaveTextContent(/Vision HUD/i);
    expect(screen.getByTestId('vision-hud-title')).toHaveTextContent(/^Vision HUD$/i);
    expect(screen.getByText('Camera')).toBeDefined();
  });

  it('does not render a camera selector row for a single camera', async () => {
    const { enumerateDevices } = installCameraMock([
      { kind: 'videoinput', deviceId: 'cam-only', label: 'Solo camera' } as MediaDeviceInfo,
    ]);
    installFetch();

    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);

    await waitFor(() => expect(enumerateDevices).toHaveBeenCalled());
    expect(screen.queryByTestId('hud-camera-select')).toBeNull();
    expect(screen.queryByText('Camera')).toBeNull();
  });

  it('does not render a camera selector row when no cameras are found', async () => {
    const { enumerateDevices } = installCameraMock([]);
    installFetch();

    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);

    await waitFor(() => expect(enumerateDevices).toHaveBeenCalled());
    expect(screen.queryByTestId('hud-camera-select')).toBeNull();
  });

  it('calls onClose when close button is clicked', () => {
    installFetch();
    const handleClose = vi.fn();
    render(
      <VisionCompanionHUD
        isOpen={true}
        onClose={handleClose}
      />
    );

    fireEvent.click(screen.getByLabelText('Close Vision HUD'));
    expect(handleClose).toHaveBeenCalledTimes(1);
  });

  it('notifies onPositionChange with viewport coordinates when mounted and open', () => {
    installFetch();
    const handlePositionChange = vi.fn();
    render(
      <VisionCompanionHUD
        isOpen={true}
        onClose={vi.fn()}
        onPositionChange={handlePositionChange}
      />
    );

    expect(handlePositionChange).toHaveBeenCalledWith(
      expect.objectContaining({
        x: expect.any(Number),
        y: expect.any(Number),
      })
    );
  });

  it('notifies onPositionChange with null when closed', () => {
    installFetch();
    const handlePositionChange = vi.fn();
    const { rerender } = render(
      <VisionCompanionHUD
        isOpen={true}
        onClose={vi.fn()}
        onPositionChange={handlePositionChange}
      />
    );

    rerender(
      <VisionCompanionHUD
        isOpen={false}
        onClose={vi.fn()}
        onPositionChange={handlePositionChange}
      />
    );

    expect(handlePositionChange).toHaveBeenCalledWith(null);
  });

  it('fetches telemetry with cookie credentials and a bearer fallback', async () => {
    localStorage.setItem('potaeto_device_token', 'device-token');
    const calls = installFetch();
    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);

    await waitFor(() => {
      expect(calls.some(([url]) => url === '/v1/hardware/telemetry')).toBe(true);
    });

    const [, init] = calls.find(([url]) => url === '/v1/hardware/telemetry')!;
    expect(init?.credentials).toBe('include');
    expect((init?.headers as Record<string, string>).Authorization).toBe(
      'Bearer device-token',
    );
    await waitFor(() => expect(screen.getByText('🤖 curious')).toBeDefined());
  });

  it('captures a screen frame, analyzes it, and triggers onAnalyze', async () => {
    const handleAnalyze = vi.fn();
    localStorage.setItem('potaeto_device_token', 'device-token');
    const calls = installFetch();

    render(
      <VisionCompanionHUD
        isOpen={true}
        onClose={vi.fn()}
        onAnalyze={handleAnalyze}
      />
    );

    fireEvent.click(screen.getByText(/Snap & Analyze/i));

    await waitFor(() => {
      expect(handleAnalyze).toHaveBeenCalledWith(
        expect.objectContaining({
          description: 'Identified a silver laptop and coffee cup on table',
        })
      );
    });

    expect(screen.getByText(/Identified a silver laptop and coffee cup on table/i)).toBeDefined();

    const [, init] = calls.find(([url]) => url === '/v1/vision/analyze')!;
    expect(init?.credentials).toBe('include');
    expect((init?.headers as Record<string, string>).Authorization).toBe(
      'Bearer device-token',
    );
    const body = JSON.parse(String(init?.body));
    expect(body.image_base64).toBe('U0NSRUVO');
    expect(body.include_telemetry).toBe(true);
  });

  it('shows "Screen capture unavailable" and never submits a blank frame', async () => {
    vi.mocked(captureScreen).mockRejectedValue(new Error('denied'));
    const calls = installFetch();

    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);

    fireEvent.click(screen.getByText(/Snap & Analyze/i));

    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent(/Screen capture unavailable/i);
    });
    expect(calls.some(([url]) => url.includes('/vision/analyze'))).toBe(false);
  });

  it('surfaces an analyze error without crashing', async () => {
    installFetch({ analyzeOk: false, analyzeStatus: 503 });

    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);
    fireEvent.click(screen.getByText(/Snap & Analyze/i));

    await waitFor(() => {
      expect(screen.getByText(/Vision analysis is not configured/i)).toBeDefined();
    });
  });

  it('previews a selected file with a bounded 320px thumbnail and defers analyze', async () => {
    const readAsDataUrl = vi.spyOn(FileReader.prototype, 'readAsDataURL');
    const calls = installFetch();
    installCanvasMock();

    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);

    const file = makeImageFile();
    fireEvent.change(screen.getByLabelText('Upload image'), {
      target: { files: [file] },
    });

    const preview = await screen.findByTestId('upload-preview');
    expect(preview.getAttribute('src')).toMatch(/^data:image\/jpeg;base64,/);
    expect(createImageBitmapMock).toHaveBeenCalledWith(expect.any(File), {
      resizeWidth: 320,
      resizeQuality: 'low',
    });
    expect(createImageBitmapMock).not.toHaveBeenCalledWith(expect.any(File));
    expect(readAsDataUrl).not.toHaveBeenCalled();
    expect(calls.some(([url]) => url.includes('/vision/analyze'))).toBe(false);
  });

  it('shows a filename and size tile when a thumbnail cannot be created', async () => {
    vi.stubGlobal('createImageBitmap', undefined);
    const calls = installFetch();

    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);

    fireEvent.change(screen.getByLabelText('Upload image'), {
      target: { files: [makeImageFile('holiday-photo.png')] },
    });

    const fallback = await screen.findByTestId('upload-preview-fallback');
    expect(fallback).toHaveTextContent(/holiday-photo\.png/);
    expect(fallback).toHaveTextContent(/\d+ (KB|MB)/);
    expect(screen.queryByTestId('upload-preview')).toBeNull();
    expect(calls.some(([url]) => url.includes('/vision/analyze'))).toBe(false);
  });

  it('uploads the original file with analyzeVisionFile and never re-encodes it', async () => {
    const handleAnalyze = vi.fn();
    const calls = installFetch();
    installCanvasMock();
    const analyzeVisionFile = vi.spyOn(CoreClient.prototype, 'analyzeVisionFile');
    const analyzeVision = vi.spyOn(CoreClient.prototype, 'analyzeVision');

    render(
      <VisionCompanionHUD
        isOpen={true}
        onClose={vi.fn()}
        onAnalyze={handleAnalyze}
      />
    );

    const file = makeImageFile();
    fireEvent.change(screen.getByLabelText('Upload image'), {
      target: { files: [file] },
    });
    await screen.findByTestId('upload-preview');

    fireEvent.click(screen.getByText(/Analyze uploaded image/i));

    await waitFor(() => {
      expect(handleAnalyze).toHaveBeenCalledWith(
        expect.objectContaining({
          description: 'Identified a silver laptop and coffee cup on table',
          imageBase64: '',
        })
      );
    });

    expect(analyzeVisionFile).toHaveBeenCalledTimes(1);
    expect(analyzeVisionFile.mock.calls[0][0]).toBe(file);
    expect(analyzeVisionFile.mock.calls[0][1]).toEqual({
      prompt: 'Describe what you see in detail.',
      includeTelemetry: true,
    });
    expect(analyzeVision).not.toHaveBeenCalled();
    expect(imageMocks.prepareImageForUpload).not.toHaveBeenCalled();

    const analyzeCall = calls.find(([url]) => url.includes('/vision/analyze'));
    expect(analyzeCall).toBeDefined();
    const form = analyzeCall![1]?.body as FormData;
    expect(form).toBeInstanceOf(FormData);
    const uploaded = form.get('file') as File;
    expect(uploaded).toBeInstanceOf(File);
    expect(uploaded.name).toBe(file.name);
    expect(uploaded.size).toBe(file.size);
    expect(form.get('prompt')).toBe('Describe what you see in detail.');
    expect(form.get('include_telemetry')).toBe('true');
    expect((analyzeCall![1]?.headers as Record<string, string>).Authorization).toBeUndefined();

    // The File and its preview do not outlive the analysis.
    expect(screen.queryByTestId('upload-preview')).toBeNull();
    expect(screen.queryByText(/Analyze uploaded image/i)).toBeNull();
    expect(screen.getByText(/Identified a silver laptop and coffee cup on table/i)).toBeDefined();
  });

  it('does not decode a 48 MP upload in the renderer', async () => {
    installFetch();
    const canvas = installCanvasMock();
    const readAsDataUrl = vi.spyOn(FileReader.prototype, 'readAsDataURL');
    const ImageConstructor = vi.fn();
    vi.stubGlobal('Image', ImageConstructor);

    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);

    const file = new File([new Uint8Array([0xff, 0xd8, 0xff])], '48mp.jpg', {
      type: 'image/jpeg',
    });
    // The size is irrelevant to decoding; what matters is that no code path
    // asks the decoder for the source dimensions.
    Object.defineProperty(file, 'size', { value: 6 * 1024 * 1024 });

    fireEvent.change(screen.getByLabelText('Upload image'), {
      target: { files: [file] },
    });
    await screen.findByTestId('upload-preview');

    fireEvent.click(screen.getByText(/Analyze uploaded image/i));

    await waitFor(() =>
      expect(screen.getByText(/Identified a silver laptop and coffee cup on table/i)).toBeDefined(),
    );

    // Exactly one decode: the bounded 320 px preview. There is no second,
    // full-resolution bitmap and no canvas re-encode for upload.
    expect(createImageBitmapMock).toHaveBeenCalledTimes(1);
    expect(createImageBitmapMock).toHaveBeenCalledWith(file, {
      resizeWidth: 320,
      resizeQuality: 'low',
    });
    for (const call of createImageBitmapMock.mock.calls) {
      expect(call[1]).toMatchObject({ resizeWidth: 320 });
    }
    expect(canvas.toDataURL).toHaveBeenCalledTimes(1);
    expect(canvas.toDataURL).toHaveBeenCalledWith('image/jpeg', 0.6);
    expect(canvas.drawImage).toHaveBeenCalledTimes(1);
    expect(canvas.drawImage).not.toHaveBeenCalledWith(expect.anything(), 0, 0, 1600, 600);
    expect(ImageConstructor).not.toHaveBeenCalled();
    expect(readAsDataUrl).not.toHaveBeenCalled();
    expect(imageMocks.prepareImageForUpload).not.toHaveBeenCalled();
  });

  it('keeps the bounded preview while the multipart upload is in flight', async () => {
    const calls = installFetch();
    installCanvasMock();

    let resolveUpload: (value: VisionAnalyzeResult) => void = () => {};
    vi.spyOn(CoreClient.prototype, 'analyzeVisionFile').mockReturnValueOnce(
      new Promise<VisionAnalyzeResult>((resolve) => {
        resolveUpload = resolve;
      }),
    );

    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);

    fireEvent.change(screen.getByLabelText('Upload image'), {
      target: { files: [makeImageFile()] },
    });
    await screen.findByTestId('upload-preview');

    fireEvent.click(screen.getByText(/Analyze uploaded image/i));

    await waitFor(() =>
      expect(screen.getByRole('button', { name: /Analyzing…/i })).toBeDisabled(),
    );
    expect(screen.getByTestId('upload-preview')).toBeDefined();
    expect(calls.some(([url]) => url.includes('/vision/analyze'))).toBe(false);

    resolveUpload({
      ok: true,
      description: 'Uploaded frame analyzed',
      telemetry: null,
      provider: 'openrouter',
      model: 'test/vision',
      dimensions: {
        original_width: 100,
        original_height: 100,
        processed_width: 100,
        processed_height: 100,
      },
    });

    await waitFor(() =>
      expect(screen.getByText(/Uploaded frame analyzed/i)).toBeDefined(),
    );
    expect(screen.queryByTestId('upload-preview')).toBeNull();
  });

  it('surfaces a server error for an upload without a local decode', async () => {
    const calls = installFetch({ analyzeOk: false, analyzeStatus: 503 });
    installCanvasMock();

    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);

    fireEvent.change(screen.getByLabelText('Upload image'), {
      target: { files: [makeImageFile('unreadable-by-client.png')] },
    });
    await screen.findByTestId('upload-preview');

    fireEvent.click(screen.getByText(/Analyze uploaded image/i));

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(
        /Vision analysis is not configured/i,
      );
    });
    expect(screen.queryByTestId('upload-preview')).toBeNull();
    expect(calls.some(([url]) => url.includes('/vision/analyze'))).toBe(true);
    expect(imageMocks.prepareImageForUpload).not.toHaveBeenCalled();
  });

  it('rejects non-image uploads with a visible error', async () => {
    const calls = installFetch();
    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);

    const file = new File(['notes'], 'notes.txt', { type: 'text/plain' });
    fireEvent.change(screen.getByLabelText('Upload image'), {
      target: { files: [file] },
    });

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Please choose an image file/i);
    });
    expect(screen.queryByTestId('upload-preview')).toBeNull();
    expect(calls.some(([url]) => url.includes('/vision/analyze'))).toBe(false);
  });

  it('rejects uploads above the 8 MB limit', async () => {
    installFetch();
    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);

    const file = makeImageFile('huge.png');
    Object.defineProperty(file, 'size', { value: MAX_UPLOAD_BYTES + 1 });

    fireEvent.change(screen.getByLabelText('Upload image'), {
      target: { files: [file] },
    });

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/max 8 MB/i);
    });
  });

  it('releases the preview and stops the camera when the HUD closes', async () => {
    const { track } = installCameraMock();
    installFetch();
    installCanvasMock();

    const { rerender } = render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);

    await waitFor(() => expect(track.stop).not.toHaveBeenCalled());

    fireEvent.change(screen.getByLabelText('Upload image'), {
      target: { files: [makeImageFile()] },
    });
    await screen.findByTestId('upload-preview');

    rerender(<VisionCompanionHUD isOpen={false} onClose={vi.fn()} />);

    expect(screen.queryByTestId('upload-preview')).toBeNull();
    expect(track.stop).toHaveBeenCalled();
  });

  it('releases the preview and stops the camera on unmount', async () => {
    const { track, stream } = installCameraMock();
    installFetch();
    installCanvasMock();

    const { unmount } = render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);
    const video = screen.getByTestId('hud-video-element') as HTMLVideoElement;

    await waitFor(() => expect(video.srcObject).toBe(stream));

    fireEvent.change(screen.getByLabelText('Upload image'), {
      target: { files: [makeImageFile()] },
    });
    await screen.findByTestId('upload-preview');

    unmount();

    expect(track.stop).toHaveBeenCalled();
    expect(video.srcObject).toBeNull();
  });

  it('stops the camera and clears srcObject before opening the system picker', async () => {
    const { track, stream } = installCameraMock();
    installFetch();

    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);
    const video = screen.getByTestId('hud-video-element') as HTMLVideoElement;
    await waitFor(() => expect(video.srcObject).toBe(stream));

    fireEvent.click(screen.getByText(/Upload image/i));

    expect(track.stop).toHaveBeenCalled();
    expect(video.srcObject).toBeNull();
  });

  it('stops the camera on hide and resumes it on visible when no file is selected', async () => {
    const { getUserMedia, stream } = installCameraMock();
    installFetch();

    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);
    const video = screen.getByTestId('hud-video-element') as HTMLVideoElement;
    await waitFor(() => expect(video.srcObject).toBe(stream));

    setVisibility('hidden');
    await waitFor(() => expect(video.srcObject).toBeNull());

    setVisibility('visible');
    await waitFor(() => expect(getUserMedia).toHaveBeenCalledTimes(2));
  });

  it('does not restart the camera while an uploaded file is selected', async () => {
    const { getUserMedia } = installCameraMock();
    installFetch();
    installCanvasMock();

    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);
    await waitFor(() => expect(getUserMedia).toHaveBeenCalledTimes(1));

    fireEvent.change(screen.getByLabelText('Upload image'), {
      target: { files: [makeImageFile()] },
    });
    await screen.findByTestId('upload-preview');

    setVisibility('hidden');
    setVisibility('visible');

    expect(getUserMedia).toHaveBeenCalledTimes(1);
  });

  it('marks the camera off when the media track ends', async () => {
    const { track, stream } = installCameraMock();
    installFetch();

    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);
    const video = screen.getByTestId('hud-video-element') as HTMLVideoElement;
    await waitFor(() => expect(video.srcObject).toBe(stream));

    const status = screen.getByTestId('hud-camera-status');
    act(() => video.dispatchEvent(new Event('playing')));
    expect(status).toHaveAttribute('aria-label', 'Camera live');

    act(() => track.onended?.(new Event('ended')));

    expect(track.stop).toHaveBeenCalled();
    expect(status).toHaveAttribute('aria-label', 'Camera off');
  });

  it('only reports the camera live once a frame is actually playing', async () => {
    const { stream } = installCameraMock();
    installFetch();

    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);
    const video = screen.getByTestId('hud-video-element') as HTMLVideoElement;
    await waitFor(() => expect(video.srcObject).toBe(stream));

    const status = screen.getByTestId('hud-camera-status');
    // getUserMedia + srcObject alone is not a playing frame: autoplay can be
    // blocked and the viewfinder then shows a frozen/black surface.
    expect(status).toHaveAttribute('aria-label', 'Camera off');

    act(() => video.dispatchEvent(new Event('playing')));

    expect(status).toHaveAttribute('aria-label', 'Camera live');
    expect(markerMocks.memMark).toHaveBeenCalledWith('cam', 'first-frame');
  });

  it('resumes the camera on window focus after a cancelled picker', async () => {
    const { getUserMedia } = installCameraMock();
    installFetch();

    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);
    await waitFor(() => expect(getUserMedia).toHaveBeenCalledTimes(1));

    fireEvent.click(screen.getByText(/Upload image/i));
    act(() => {
      window.dispatchEvent(new Event('focus'));
    });

    await waitFor(() => expect(getUserMedia).toHaveBeenCalledTimes(2));
  });

  it('releases the preview image on hide but keeps the selected file', async () => {
    installCameraMock();
    installFetch();
    installCanvasMock();

    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);

    fireEvent.change(screen.getByLabelText('Upload image'), {
      target: { files: [makeImageFile()] },
    });
    await screen.findByTestId('upload-preview');

    setVisibility('hidden');

    await waitFor(() => expect(screen.queryByTestId('upload-preview')).toBeNull());
    expect(screen.getByText(/Analyze uploaded image/i)).toBeDefined();
  });

  it('does not use mobile backdrop blur on the HUD, header, or badges', async () => {
    installFetch();
    const { container } = render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);

    await waitFor(() => expect(screen.getByTestId('hud-badge-temp')).toBeDefined());

    const bareBlurTokens = Array.from(container.querySelectorAll('[class*="backdrop-blur"]'))
      .flatMap((element) => Array.from(element.classList))
      .filter((token) => /^backdrop-blur-/.test(token));
    expect(bareBlurTokens).toEqual([]);

    expect(screen.getByTestId('vision-companion-hud').className).toContain(
      'sm:backdrop-blur-xl',
    );
    expect(screen.getByTestId('hud-header').className).toContain('sm:backdrop-blur-md');

    for (const id of ['hud-badge-temp', 'hud-badge-light', 'hud-badge-hum', 'hud-badge-state']) {
      const badge = screen.getByTestId(id);
      expect(badge.className).not.toMatch(/(^|\s)backdrop-blur-md(\s|$)/);
      expect(badge.className).toContain('bg-black/75');
    }
  });

  it('marks camera, preview, analyze, and trim lifecycle points', async () => {
    installCameraMock();
    installFetch();
    installCanvasMock();

    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);

    await waitFor(() =>
      expect(markerMocks.memMark).toHaveBeenCalledWith('cam', 'start'),
    );

    fireEvent.change(screen.getByLabelText('Upload image'), {
      target: { files: [makeImageFile()] },
    });
    await screen.findByTestId('upload-preview');

    expect(markerMocks.memMark).toHaveBeenCalledWith('preview:decode', 'start');
    expect(markerMocks.memMark).toHaveBeenCalledWith(
      'preview:decode:end',
      expect.any(Number),
    );

    fireEvent.click(screen.getByText(/Analyze uploaded image/i));
    await waitFor(() =>
      expect(markerMocks.memMark).toHaveBeenCalledWith('analyze', 'end'),
    );

    act(() => {
      window.dispatchEvent(
        new CustomEvent('potaeto:trim', { detail: { level: 'UI_HIDDEN' } }),
      );
    });
    expect(markerMocks.memMark).toHaveBeenCalledWith('trim', 'UI_HIDDEN');
  });

  it('flags a pending picker and clears it when a selection arrives', async () => {
    installFetch();
    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);

    fireEvent.click(screen.getByText(/Upload image/i));
    expect(localStorage.getItem(VISION_UPLOAD_PENDING_KEY)).not.toBeNull();
    expect(JSON.parse(localStorage.getItem(VISION_UPLOAD_PENDING_KEY)!).at).toEqual(
      expect.any(Number),
    );

    fireEvent.change(screen.getByLabelText('Upload image'), {
      target: { files: [makeImageFile()] },
    });

    expect(localStorage.getItem(VISION_UPLOAD_PENDING_KEY)).toBeNull();
  });

  it('shows a recovery notice when a previous upload was interrupted', async () => {
    installFetch();
    localStorage.setItem(
      VISION_UPLOAD_PENDING_KEY,
      JSON.stringify({ at: Date.now() }),
    );

    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);

    expect(
      await screen.findByText(/Upload was interrupted\. Please choose the image again\./i),
    ).toBeDefined();
  });

  it('clears the interrupted-upload breadcrumb after a successful analysis', async () => {
    installFetch();
    installCanvasMock();
    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);

    fireEvent.change(screen.getByLabelText('Upload image'), {
      target: { files: [makeImageFile()] },
    });
    await screen.findByTestId('upload-preview');

    localStorage.setItem(
      VISION_UPLOAD_PENDING_KEY,
      JSON.stringify({ at: Date.now() }),
    );

    fireEvent.click(screen.getByText(/Analyze uploaded image/i));

    await waitFor(() =>
      expect(localStorage.getItem(VISION_UPLOAD_PENDING_KEY)).toBeNull(),
    );
  });

  it('clears the breadcrumb when the HUD closes explicitly', () => {
    installFetch();
    localStorage.setItem(
      VISION_UPLOAD_PENDING_KEY,
      JSON.stringify({ at: Date.now() }),
    );

    render(<VisionCompanionHUD isOpen={true} onClose={vi.fn()} />);

    fireEvent.click(screen.getByLabelText('Close Vision HUD'));

    expect(localStorage.getItem(VISION_UPLOAD_PENDING_KEY)).toBeNull();
  });
});
