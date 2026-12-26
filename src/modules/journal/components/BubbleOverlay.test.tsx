import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { BubbleOverlay, type OverlayBubble } from './BubbleOverlay';

const BUBBLE: OverlayBubble = {
  category: 'why',
  text: 'What changed this week?',
  engaged: false,
  pinned: false,
};

describe('BubbleOverlay', () => {
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('renders the bubble and wires dismiss, pin and mute', () => {
    const onDismiss = vi.fn();
    const onPin = vi.fn();
    const onMuteCategory = vi.fn();
    render(
      <BubbleOverlay
        bubbles={[BUBBLE]}
        onDismiss={onDismiss}
        onPin={onPin}
        onMuteCategory={onMuteCategory}
      />,
    );

    expect(screen.getByText('What changed this week?')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /pin/i }));
    expect(onPin).toHaveBeenCalledWith(BUBBLE);
    fireEvent.click(screen.getByRole('button', { name: /mute why/i }));
    expect(onMuteCategory).toHaveBeenCalledWith(BUBBLE.category);
    fireEvent.click(screen.getByRole('button', { name: /dismiss/i }));
    expect(onDismiss).toHaveBeenCalledWith(BUBBLE);
  });

  it('mutes the category on long-press', () => {
    vi.useFakeTimers();
    const onMuteCategory = vi.fn();
    render(
      <BubbleOverlay
        bubbles={[BUBBLE]}
        onDismiss={vi.fn()}
        onPin={vi.fn()}
        onMuteCategory={onMuteCategory}
      />,
    );
    const bubble = screen.getByText('What changed this week?');
    fireEvent.pointerDown(bubble);
    vi.advanceTimersByTime(700);
    expect(onMuteCategory).toHaveBeenCalledWith(BUBBLE.category);
  });

  it('renders without stealing focus and renders nothing when empty', () => {
    const { container } = render(
      <BubbleOverlay bubbles={[]} onDismiss={vi.fn()} onPin={vi.fn()} onMuteCategory={vi.fn()} />,
    );
    expect(container.firstChild).toBeNull();
    cleanup();

    render(
      <BubbleOverlay
        bubbles={[BUBBLE]}
        onDismiss={vi.fn()}
        onPin={vi.fn()}
        onMuteCategory={vi.fn()}
      />,
    );
    expect(document.activeElement).toBe(document.body);
  });
});
