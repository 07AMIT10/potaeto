import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, cleanup } from '@testing-library/react';
import { LiveCaptions, cleanSpokenText } from './LiveCaptions';

describe('LiveCaptions', () => {
  beforeEach(() => {
    localStorage.clear();
    vi.restoreAllMocks();
  });

  afterEach(() => {
    cleanup();
  });

  it('renders words correctly from speech text', () => {
    render(<LiveCaptions text="Hello from 3D Potaeto world" isStreaming={false} />);

    expect(screen.getByTestId('live-captions-text')).toHaveTextContent('Hello from 3D Potaeto world');
  });

  it('strips internal memory citations and system tags from captions', () => {
    const raw = '### Update [potaeto-oss-repository-live-2026-11-13]\n* Natural speech [model-restriction-2026] active!';
    const cleaned = cleanSpokenText(raw);
    expect(cleaned).toBe('Update Natural speech active!');

    render(<LiveCaptions text={raw} />);
    const captionEl = screen.getByTestId('live-captions-text');
    expect(captionEl).toHaveTextContent('Update Natural speech active!');
    expect(captionEl).not.toHaveTextContent('potaeto-oss-repository-live');
    expect(captionEl).not.toHaveTextContent('model-restriction');
  });

  it('renders scroll container with compact non-overflowing max-height classes', () => {
    render(<LiveCaptions text="Checking max height constraints to keep 3D voice view clean and non-overflowing." />);

    const scrollContainer = screen.getByTestId('live-captions-scroll-container');
    expect(scrollContainer).toBeInTheDocument();
    expect(scrollContainer.className).toContain('max-h-[130px]');
    expect(scrollContainer.className).toContain('overflow-y-auto');
    expect(scrollContainer.className).toContain('scrollbar-thin');
  });

  it('toggles spell-out speech preference and persists to localStorage', () => {
    render(<LiveCaptions text="Testing spell out preference" />);

    const toggleButton = screen.getByRole('button', { name: /toggle spell-out speech/i });
    expect(toggleButton).toHaveTextContent(/ON/);

    fireEvent.click(toggleButton);
    expect(toggleButton).toHaveTextContent(/OFF/);
    expect(localStorage.getItem('potaeto_spell_out')).toBe('false');

    fireEvent.click(toggleButton);
    expect(toggleButton).toHaveTextContent(/ON/);
    expect(localStorage.getItem('potaeto_spell_out')).toBe('true');
  });

  it('triggers copy on card click', async () => {
    const writeTextMock = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, {
      clipboard: {
        writeText: writeTextMock,
      },
    });

    render(<LiveCaptions text="Copy this message aloud" />);

    const copyBtn = screen.getByRole('button', { name: /copy captions text/i });
    fireEvent.click(copyBtn);

    expect(writeTextMock).toHaveBeenCalledWith('Copy this message aloud');
    expect(await screen.findByText(/copied to clipboard/i)).toBeInTheDocument();
  });

  it('triggers onOpenChat callback when full chat button is tapped', () => {
    const onOpenChat = vi.fn();
    render(<LiveCaptions text="Jump into chat" onOpenChat={onOpenChat} />);

    const openBtn = screen.getByRole('button', { name: /open full chat/i });
    fireEvent.click(openBtn);

    expect(onOpenChat).toHaveBeenCalledTimes(1);
  });

  it('renders duplex mode badges, backchannel, and interrupted status', () => {
    const { rerender } = render(
      <LiveCaptions
        text="Speaking real-time duplex dialogue"
        duplexMode={true}
        isSpeaking={true}
      />
    );

    expect(screen.getByTestId('captions-duplex-badge')).toHaveTextContent(/✨ Duplex Live/i);

    // Test backchannel indicator
    rerender(
      <LiveCaptions
        text="Speaking real-time duplex dialogue"
        duplexMode={true}
        isSpeaking={true}
        backchannelText="uh-huh"
      />
    );
    expect(screen.getByTestId('captions-backchannel-badge')).toHaveTextContent(/uh-huh/);

    // Test barge-in interrupted feedback
    rerender(
      <LiveCaptions
        text="Speaking real-time duplex dialogue"
        duplexMode={true}
        isInterrupted={true}
      />
    );
    expect(screen.getByTestId('captions-interrupted-badge')).toHaveTextContent(/⚡ Interrupted/i);

    // Test partial live transcript banner
    rerender(
      <LiveCaptions
        text="Speaking real-time duplex dialogue"
        duplexMode={true}
        partialTranscript="Wait Po, what about"
      />
    );
    expect(screen.getByTestId('captions-partial-transcript')).toHaveTextContent(/Wait Po, what about/);
  });
});
