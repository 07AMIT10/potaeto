import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, cleanup } from '@testing-library/react';
import { VoiceAmbientOrb } from './VoiceAmbientOrb';
import { speechPlayer } from '@/lib/voice/speech';

describe('VoiceAmbientOrb', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  afterEach(() => {
    cleanup();
  });

  it('renders in idle state with tap to talk prompt', () => {
    render(<VoiceAmbientOrb onTranscript={vi.fn()} />);

    const button = screen.getByRole('button', { name: /tap to speak/i });
    expect(button).toBeInTheDocument();
    expect(screen.getByText('Tap to talk')).toBeInTheDocument();
  });

  it('renders warm amber rhythmic soundwave bars and rings when isSpeaking is true', () => {
    render(<VoiceAmbientOrb onTranscript={vi.fn()} isSpeaking={true} />);

    expect(screen.getByTestId('speaking-soundwave-bars')).toBeInTheDocument();
    expect(screen.getByTestId('speaking-ring-outer')).toBeInTheDocument();
    expect(screen.getByTestId('speaking-ring-inner')).toBeInTheDocument();
    expect(screen.getByText(/speaking... tap to interrupt/i)).toBeInTheDocument();
  });

  it('triggers instant barge-in / interrupt when tapped while assistant is speaking', () => {
    const stopSpy = vi.spyOn(speechPlayer, 'stop');
    const onInterrupt = vi.fn();

    // Mock getUserMedia
    const mockStream = {
      getTracks: vi.fn().mockReturnValue([{ stop: vi.fn() }]),
    };
    Object.assign(navigator, {
      mediaDevices: {
        getUserMedia: vi.fn().mockResolvedValue(mockStream),
      },
    });

    render(
      <VoiceAmbientOrb
        onTranscript={vi.fn()}
        isSpeaking={true}
        onInterrupt={onInterrupt}
      />
    );

    const button = screen.getByRole('button', { name: /interrupt speech and talk/i });
    fireEvent.click(button);

    expect(stopSpy).toHaveBeenCalled();
    expect(onInterrupt).toHaveBeenCalled();
  });

  it('renders duplex live status badge when duplexMode is enabled', () => {
    render(<VoiceAmbientOrb onTranscript={vi.fn()} duplexMode={true} />);

    const badge = screen.getByTestId('duplex-status-badge');
    expect(badge).toBeInTheDocument();
    expect(badge).toHaveTextContent(/✨ Duplex Live/i);
  });

  it('renders subtle backchannel indicator when user says feedback token', () => {
    render(
      <VoiceAmbientOrb
        onTranscript={vi.fn()}
        duplexMode={true}
        lastBackchannel="uh-huh"
      />
    );

    const indicator = screen.getByTestId('backchannel-indicator');
    expect(indicator).toBeInTheDocument();
    expect(indicator).toHaveTextContent(/uh-huh/);
  });

  it('renders instant visual feedback on barge-in / interrupt', () => {
    render(
      <VoiceAmbientOrb
        onTranscript={vi.fn()}
        duplexMode={true}
        lastBargeIn={true}
      />
    );

    const bargeIndicator = screen.getByTestId('barge-in-indicator');
    expect(bargeIndicator).toBeInTheDocument();
    expect(bargeIndicator).toHaveTextContent(/⚡ Interrupted/i);
    expect(screen.getAllByText('⚡ Interrupted').length).toBeGreaterThanOrEqual(1);
  });

  it('renders dual overlapping rings when user and Po talk simultaneously', () => {
    render(
      <VoiceAmbientOrb
        onTranscript={vi.fn()}
        duplexMode={true}
        duplexState="overlapping"
      />
    );

    expect(screen.getByTestId('overlapping-ring-outer')).toBeInTheDocument();
    expect(screen.getByTestId('overlapping-ring-inner')).toBeInTheDocument();
    expect(screen.getByText('Simultaneous talk...')).toBeInTheDocument();
  });

  describe('Hands-Free Mode', () => {
    it('renders glowing Auto Hands-Free status badge when handsFree is true', () => {
      render(
        <VoiceAmbientOrb
          onTranscript={vi.fn()}
          handsFree={true}
          handsFreeState="listening"
        />
      );

      const badge = screen.getByTestId('hands-free-status-badge');
      expect(badge).toBeInTheDocument();
      expect(badge).toHaveTextContent(/🎙️ Auto Hands-Free/i);
      expect(badge).toHaveTextContent(/listening/i);
    });

    it('renders subtle green pulsing rings and auto listening prompt when handsFreeState is listening', () => {
      render(
        <VoiceAmbientOrb
          onTranscript={vi.fn()}
          handsFree={true}
          handsFreeState="listening"
        />
      );

      expect(screen.getByTestId('hands-free-listening-ring')).toBeInTheDocument();
      expect(screen.getByText(/auto listening... speak anytime/i)).toBeInTheDocument();
    });

    it('renders glowing red rings and speaking prompt when handsFreeState is speaking', () => {
      render(
        <VoiceAmbientOrb
          onTranscript={vi.fn()}
          handsFree={true}
          handsFreeState="speaking"
        />
      );

      expect(screen.getByTestId('audio-reactive-outer')).toBeInTheDocument();
      expect(screen.getByTestId('audio-reactive-inner')).toBeInTheDocument();
      expect(screen.getByText(/listening... speak freely/i)).toBeInTheDocument();
    });

    it('renders gold ripple rings and processing prompt when handsFreeState is committing', () => {
      render(
        <VoiceAmbientOrb
          onTranscript={vi.fn()}
          handsFree={true}
          handsFreeState="committing"
        />
      );

      expect(screen.getByTestId('committing-ring-outer')).toBeInTheDocument();
      expect(screen.getByTestId('committing-ring-inner')).toBeInTheDocument();
      expect(screen.getByText(/processing speech.../i)).toBeInTheDocument();
    });

    it('triggers interrupt when tapped while assistant is speaking in hands-free mode', () => {
      const onInterrupt = vi.fn();
      const stopSpy = vi.spyOn(speechPlayer, 'stop');

      render(
        <VoiceAmbientOrb
          onTranscript={vi.fn()}
          handsFree={true}
          isSpeaking={true}
          onInterrupt={onInterrupt}
        />
      );

      const button = screen.getByRole('button', { name: /interrupt speech and talk/i });
      fireEvent.click(button);

      expect(stopSpy).toHaveBeenCalled();
      expect(onInterrupt).toHaveBeenCalled();
    });
  });
});
