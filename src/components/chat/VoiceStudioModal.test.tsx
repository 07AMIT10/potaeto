import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, cleanup } from '@testing-library/react';
import { VoiceStudioModal } from './VoiceStudioModal';
import { speechPlayer } from '@/modules/voice/lib/speech';

vi.mock('@/modules/voice/lib/speech', () => ({
  speechPlayer: {
    speak: vi.fn().mockResolvedValue(true),
    stop: vi.fn(),
    isSpeaking: vi.fn().mockReturnValue(false),
  },
}));

describe('VoiceStudioModal', () => {
  beforeEach(() => {
    cleanup();
    vi.clearAllMocks();
    localStorage.clear();
  });

  it('does not render when isOpen is false', () => {
    const { container } = render(
      <VoiceStudioModal
        isOpen={false}
        onClose={vi.fn()}
        selectedVoice="kokoro:af_bella+af_heart"
        onSelectVoice={vi.fn()}
        speechSpeed={1.0}
        onSpeedChange={vi.fn()}
      />
    );
    expect(container.firstChild).toBeNull();
  });

  it('renders correctly when isOpen is true with Kokoro controls', () => {
    render(
      <VoiceStudioModal
        isOpen={true}
        onClose={vi.fn()}
        selectedVoice="kokoro:af_bella+af_heart"
        onSelectVoice={vi.fn()}
        speechSpeed={1.0}
        onSpeedChange={vi.fn()}
      />
    );

    expect(screen.getByText('Voice & Audio Studio')).toBeDefined();
    expect(screen.getAllByText(/Kokoro/).length).toBeGreaterThan(0);
    expect(screen.getByText(/SuperTonic 3/)).toBeDefined();
    expect(screen.getByText(/Piper/)).toBeDefined();
    expect(screen.getByText(/Po Blend/)).toBeDefined();
  });

  it('switches to SuperTonic 3 and reveals flow-matching styles and steps', () => {
    render(
      <VoiceStudioModal
        isOpen={true}
        onClose={vi.fn()}
        selectedVoice="kokoro:af_bella+af_heart"
        onSelectVoice={vi.fn()}
        speechSpeed={1.0}
        onSpeedChange={vi.fn()}
      />
    );

    const supertonicBtn = screen.getByLabelText(/Select SuperTonic 3/i);
    fireEvent.click(supertonicBtn);

    expect(screen.getByText(/SuperTonic 3 Tonality Style/i)).toBeDefined();
    expect(screen.getByText('F1 Expressive')).toBeDefined();
    expect(screen.getByText('M1 Resonant')).toBeDefined();
    expect(screen.getByText('Diffusion Quality')).toBeDefined();
  });

  it('calls onSelectVoice and onSpeedChange on Save & Apply', () => {
    const handleSelectVoice = vi.fn();
    const handleSpeedChange = vi.fn();
    const handleClose = vi.fn();

    render(
      <VoiceStudioModal
        isOpen={true}
        onClose={handleClose}
        selectedVoice="kokoro:af_bella+af_heart"
        onSelectVoice={handleSelectVoice}
        speechSpeed={1.0}
        onSpeedChange={handleSpeedChange}
      />
    );

    const slider = screen.getByLabelText(/Speech Rate & Pacing/i);
    fireEvent.change(slider, { target: { value: '1.2' } });

    const applyBtn = screen.getByLabelText(/Save & Apply/i);
    fireEvent.click(applyBtn);

    expect(handleSelectVoice).toHaveBeenCalled();
    expect(handleSpeedChange).toHaveBeenCalledWith(1.2);
    expect(handleClose).toHaveBeenCalled();
    expect(localStorage.getItem('potaeto_voice_speed')).toBe('1.2');
  });

  it('triggers speechPlayer.speak when Preview Voice button is clicked', async () => {
    render(
      <VoiceStudioModal
        isOpen={true}
        onClose={vi.fn()}
        selectedVoice="kokoro:af_bella+af_heart"
        onSelectVoice={vi.fn()}
        speechSpeed={1.0}
        onSpeedChange={vi.fn()}
      />
    );

    const previewBtn = screen.getByLabelText(/Preview Voice/i);
    fireEvent.click(previewBtn);

    expect(speechPlayer.speak).toHaveBeenCalledWith(
      expect.stringContaining('Hello! I am Po'),
      expect.objectContaining({
        rate: 1.0,
      })
    );
  });
});
