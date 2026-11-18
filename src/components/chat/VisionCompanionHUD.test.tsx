import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, cleanup, waitFor } from '@testing-library/react';
import { VisionCompanionHUD } from './VisionCompanionHUD';
import { captureScreen } from '@/lib/vision/screen';
import { MAX_UPLOAD_BYTES } from '@/lib/vision/image';

vi.mock('@/lib/vision/screen', () => ({
  captureScreen: vi.fn(),
  ScreenCaptureUnavailableError: class extends Error {},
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

describe('VisionCompanionHUD', () => {
  beforeEach(() => {
    cleanup();
    vi.clearAllMocks();
    localStorage.clear();
    vi.mocked(captureScreen).mockResolvedValue('data:image/png;base64,U0NSRUVO');
  });

  afterEach(() => {
    cleanup();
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
    expect(screen.getByText(/Po Vision HUD/i)).toBeDefined();
    expect(screen.getByText(/Snap & Analyze/i)).toBeDefined();
    expect(screen.getByText(/Upload image/i)).toBeDefined();
    expect(screen.getByLabelText('Upload image')).toBeDefined();
    expect(screen.getByPlaceholderText(/Vision instruction for Po/i)).toBeDefined();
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

  it('uploads an image, previews it, and analyzes through the same path', async () => {
    const handleAnalyze = vi.fn();
    const calls = installFetch();

    render(
      <VisionCompanionHUD
        isOpen={true}
        onClose={vi.fn()}
        onAnalyze={handleAnalyze}
      />
    );

    const input = screen.getByLabelText('Upload image');
    fireEvent.change(input, { target: { files: [makeImageFile()] } });

    await waitFor(() => {
      expect(screen.getByTestId('upload-preview')).toBeDefined();
    });

    fireEvent.click(screen.getByText(/Analyze uploaded image/i));

    await waitFor(() => {
      expect(handleAnalyze).toHaveBeenCalledWith(
        expect.objectContaining({
          description: 'Identified a silver laptop and coffee cup on table',
        })
      );
    });

    const analyzeCall = calls.find(([url]) => url.includes('/vision/analyze'));
    expect(analyzeCall).toBeDefined();
    const body = JSON.parse(String(analyzeCall![1]?.body));
    expect(body.image_base64).toBeTruthy();
    expect(body.image_base64.startsWith('data:')).toBe(false);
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
});
