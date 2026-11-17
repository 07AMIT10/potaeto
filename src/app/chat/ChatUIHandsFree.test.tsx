import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { LocalDb } from '@/lib/core/db';
import { ChatUI } from '../(app)/chat/[entityId]/ChatUI';

let testDb: LocalDb;

vi.mock('@/components/providers/CoreProvider', () => ({
  useCore: () => ({
    client: {
      chatStream: vi.fn(),
      listModels: vi.fn().mockResolvedValue({ models: [], activeModel: null }),
    },
    db: testDb,
    conversationId: 'conv-test-hands-free',
    syncVersion: 0,
    online: true,
  }),
}));

vi.mock('@/lib/chat/sounds', () => ({
  playMessageSend: vi.fn(),
  playMessageReceive: vi.fn(),
  playReaction: vi.fn(),
  isSoundEnabled: () => false,
  setSoundEnabled: vi.fn(),
}));

describe('ChatUI Hands-Free Mode & Voice Persona Selection', () => {
  beforeEach(async () => {
    window.HTMLElement.prototype.scrollIntoView = vi.fn();
    localStorage.clear();
    testDb = new LocalDb('test-chat-ui-hf');
    await Promise.all([testDb.messages.clear(), testDb.outbox.clear(), testDb.meta.clear()]);

    const mockStream = {
      getTracks: vi.fn().mockReturnValue([{ stop: vi.fn() }]),
    };
    Object.assign(navigator, {
      mediaDevices: {
        getUserMedia: vi.fn().mockResolvedValue(mockStream),
      },
    });
  });

  afterEach(async () => {
    cleanup();
    if (testDb) {
      await testDb.delete();
    }
  });

  it('renders Hands-Free toggle button and persists user choice in localStorage', async () => {
    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);

    const toggleBtn = screen.getByTestId('hands-free-toggle-btn');
    expect(toggleBtn).toBeInTheDocument();
    expect(toggleBtn).toHaveAttribute('aria-pressed', 'false');

    // Click to enable Hands-Free Mode
    fireEvent.click(toggleBtn);
    expect(toggleBtn).toHaveAttribute('aria-pressed', 'true');
    expect(localStorage.getItem('potaeto_voice_hands_free_mode')).toBe('true');

    // Auto Hands-Free badge is rendered in the Voice stage
    expect(screen.getByTestId('hands-free-status-badge')).toBeInTheDocument();
    expect(screen.getByText(/🎙️ Auto Hands-Free/i)).toBeInTheDocument();

    // Click again to disable Hands-Free Mode
    fireEvent.click(toggleBtn);
    expect(toggleBtn).toHaveAttribute('aria-pressed', 'false');
    expect(localStorage.getItem('potaeto_voice_hands_free_mode')).toBe('false');
  });

  it('renders Voice Persona picker with Kokoro 24kHz and SuperTonic options and persists selection', async () => {
    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);

    const voicePicker = screen.getByTestId('voice-persona-picker') as HTMLSelectElement;
    expect(voicePicker).toBeInTheDocument();

    // Verify all voice personas exist in the dropdown
    const options = Array.from(voicePicker.options).map((opt) => opt.value);
    expect(options).toContain('kokoro:af_bella+af_heart');
    expect(options).toContain('kokoro:af_heart');
    expect(options).toContain('kokoro:af_bella');
    expect(options).toContain('supertonic:expressive');
    expect(options).toContain('en_US-lessac-medium');

    // Default to Kokoro Blended 24kHz studio voice
    expect(voicePicker.value).toBe('kokoro:af_bella+af_heart');

    // Change to SuperTonic 3 Flow-Matching voice
    fireEvent.change(voicePicker, { target: { value: 'supertonic:expressive' } });
    expect(voicePicker.value).toBe('supertonic:expressive');
    expect(localStorage.getItem('potaeto_voice_persona')).toBe('supertonic:expressive');
  });

  it('surfaces Hands-Free status indicator banner in Classic mode and allows pausing or switching back to Voice mode', async () => {
    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);

    // Enable Hands-Free in Voice mode first
    const toggleBtn = screen.getByTestId('hands-free-toggle-btn');
    fireEvent.click(toggleBtn);
    expect(toggleBtn).toHaveAttribute('aria-pressed', 'true');

    // Switch to Classic Chat mode
    const classicBtn = screen.getByRole('button', { name: /classic chat mode/i });
    fireEvent.click(classicBtn);

    // Hands-Free toggle button is STILL prominent, visible, and pressed in Classic mode
    expect(screen.getByTestId('hands-free-toggle-btn')).toBeInTheDocument();
    expect(screen.getByTestId('hands-free-toggle-btn')).toHaveAttribute('aria-pressed', 'true');

    // Non-intrusive Hands-Free live indicator banner is displayed in Classic mode
    const liveBanner = screen.getByTestId('classic-hands-free-banner');
    expect(liveBanner).toBeInTheDocument();
    expect(liveBanner).toHaveTextContent(/voice listening active/i);

    // Single-tap pause button on banner pauses hands-free
    const pauseBtn = screen.getByTestId('classic-pause-hands-free-btn');
    fireEvent.click(pauseBtn);
    expect(screen.queryByTestId('classic-hands-free-banner')).not.toBeInTheDocument();
    expect(screen.getByTestId('hands-free-toggle-btn')).toHaveAttribute('aria-pressed', 'false');

    // Re-enable hands-free via the top bar toggle
    fireEvent.click(screen.getByTestId('hands-free-toggle-btn'));
    expect(screen.getByTestId('classic-hands-free-banner')).toBeInTheDocument();

    // Single-tap "3D Voice" button on banner switches back to 3D Voice mode
    const switchVoiceBtn = screen.getByTestId('classic-switch-voice-btn');
    fireEvent.click(switchVoiceBtn);

    // Returned to 3D Voice mode: Voice mode button is active and ambient orb status badge is present
    expect(screen.getByRole('button', { name: /3d voice mode/i })).toHaveClass('font-semibold');
    expect(screen.getByTestId('hands-free-status-badge')).toBeInTheDocument();
  });
});
