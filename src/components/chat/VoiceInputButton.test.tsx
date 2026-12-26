import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, cleanup, waitFor } from '@testing-library/react';
import { VoiceInputButton } from './VoiceInputButton';
import { postVoiceTranscribe } from '@/modules/voice/lib/transcribe';

vi.mock('@/modules/voice/lib/transcribe', () => ({
  postVoiceTranscribe: vi.fn(),
}));

class MockMediaRecorder {
  static isTypeSupported = vi.fn(() => true);

  state: 'inactive' | 'recording' = 'inactive';
  mimeType = 'audio/webm';
  ondataavailable: ((event: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;

  constructor(public stream: MediaStream) {}

  start() {
    this.state = 'recording';
  }

  stop() {
    this.state = 'inactive';
    this.ondataavailable?.({ data: new Blob(['recorded'], { type: 'audio/webm' }) });
    this.onstop?.();
  }
}

describe('VoiceInputButton', () => {
  beforeEach(() => {
    vi.mocked(postVoiceTranscribe).mockReset();
    vi.mocked(postVoiceTranscribe).mockResolvedValue('hello from mic');
    const stream = {
      getTracks: vi.fn().mockReturnValue([{ stop: vi.fn() }]),
    } as unknown as MediaStream;
    Object.assign(navigator, {
      mediaDevices: {
        getUserMedia: vi.fn().mockResolvedValue(stream),
      },
    });
    vi.stubGlobal('MediaRecorder', MockMediaRecorder);
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('uploads the recorded blob through the shared transcribe helper', async () => {
    const onTranscript = vi.fn();
    render(<VoiceInputButton onTranscript={onTranscript} />);

    fireEvent.click(screen.getByRole('button', { name: /start voice input/i }));
    await waitFor(() =>
      expect(
        screen.getByRole('button', { name: /stop recording and transcribe/i })
      ).toBeInTheDocument()
    );

    fireEvent.click(
      screen.getByRole('button', { name: /stop recording and transcribe/i })
    );

    await waitFor(() => expect(postVoiceTranscribe).toHaveBeenCalledTimes(1));
    const [blob, options] = vi.mocked(postVoiceTranscribe).mock.calls[0];
    expect(blob).toBeInstanceOf(Blob);
    expect(options?.filename).toBe('speech.webm');
    await waitFor(() => expect(onTranscript).toHaveBeenCalledWith('hello from mic'));
  });
});
