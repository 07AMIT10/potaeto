import React from 'react';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ChatBase, type ChatBaseProps } from './ChatBase';

const baseProps: ChatBaseProps = {
  messages: [],
  entityName: 'Potaeto',
  loading: false,
  streaming: false,
  initialLoading: false,
  latestChunkLength: 0,
  input: '',
  onInputChange: vi.fn(),
  onSend: vi.fn(),
};

function messageInput() {
  return screen.getByPlaceholderText(/message potaeto/i);
}

beforeEach(() => {
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
});

afterEach(() => {
  cleanup();
});

describe('ChatBase message rows', () => {
  it('marks every row offscreen-skippable without dropping any message', () => {
    const messages = [
      { role: 'user' as const, parts: 'hello' },
      { role: 'model' as const, parts: 'hi there' },
      { role: 'user' as const, parts: 'again' },
    ];

    render(<ChatBase {...baseProps} messages={messages} />);

    const rows = screen.getAllByTestId('chat-message');
    expect(rows).toHaveLength(messages.length);
    expect(rows[0]).toHaveAttribute('data-role', 'user');
    expect(rows[1]).toHaveAttribute('data-role', 'model');

    for (const row of rows) {
      expect(row).toHaveClass('chat-message');
      // Renders only when near the viewport, with a remembered/first-paint height.
      expect(row).toHaveClass('[content-visibility:auto]');
      expect(row).toHaveClass('[contain-intrinsic-size:auto_120px]');
    }
  });
});

const CHAT_RENDER_WINDOW = 100;

function makeMessages(count: number) {
  return Array.from({ length: count }, (_, i) => ({
    role: (i % 2 === 0 ? 'user' : 'model') as 'user' | 'model',
    parts: `message ${i}`,
  }));
}

describe('ChatBase render window', () => {
  it('renders only the last 100 of 150 messages by default', () => {
    const messages = makeMessages(150);

    render(<ChatBase {...baseProps} messages={messages} />);

    const rows = screen.getAllByTestId('chat-message');
    expect(rows).toHaveLength(CHAT_RENDER_WINDOW);
    // The window starts at global index 50, not at the first message.
    expect(rows[0]).toHaveTextContent('message 50');
    expect(rows[rows.length - 1]).toHaveTextContent('message 149');
    expect(screen.getByTestId('show-earlier-messages')).toHaveTextContent(
      'Show earlier (50 hidden)',
    );
  });

  it('reveals another 100-message step without scrolling to the top', () => {
    const messages = makeMessages(150);
    const scrollIntoView = vi.fn();
    window.HTMLElement.prototype.scrollIntoView = scrollIntoView;

    render(<ChatBase {...baseProps} messages={messages} />);
    scrollIntoView.mockClear();

    fireEvent.click(screen.getByTestId('show-earlier-messages'));

    const rows = screen.getAllByTestId('chat-message');
    expect(rows).toHaveLength(150);
    expect(rows[0]).toHaveTextContent('message 0');
    expect(screen.queryByTestId('show-earlier-messages')).not.toBeInTheDocument();
    // Widening the window mounts older rows; it must not jump the viewport.
    expect(scrollIntoView).not.toHaveBeenCalled();
  });

  it('reports the global index when reacting to the first visible row', () => {
    const onReaction = vi.fn();
    const messages = makeMessages(150);

    render(
      <ChatBase {...baseProps} messages={messages} onReaction={onReaction} />,
    );

    const rows = screen.getAllByTestId('chat-message');
    fireEvent.mouseEnter(rows[0]);
    fireEvent.click(screen.getByRole('button', { name: 'React with 👍' }));

    expect(onReaction).toHaveBeenCalledWith(50, '👍');
  });

  it('keeps the regenerate control on the true last assistant message', () => {
    const onRegenerate = vi.fn();
    const messages = makeMessages(150);

    render(
      <ChatBase
        {...baseProps}
        messages={messages}
        onRegenerate={onRegenerate}
      />,
    );

    const rows = screen.getAllByTestId('chat-message');
    const regenerate = screen.getByRole('button', { name: /regenerate response/i });
    expect(rows[rows.length - 1]).toContainElement(regenerate);

    fireEvent.click(regenerate);
    expect(onRegenerate).toHaveBeenCalledTimes(1);
  });

  it('renders short conversations in full without a Show earlier control', () => {
    const messages = makeMessages(5);

    render(<ChatBase {...baseProps} messages={messages} />);

    expect(screen.getAllByTestId('chat-message')).toHaveLength(5);
    expect(screen.queryByTestId('show-earlier-messages')).not.toBeInTheDocument();
  });

  it('resets the window on conversation change', () => {
    const messages = makeMessages(150);
    const { rerender } = render(
      <ChatBase {...baseProps} messages={messages} conversationId="conv-a" />,
    );

    fireEvent.click(screen.getByTestId('show-earlier-messages'));
    expect(screen.getAllByTestId('chat-message')).toHaveLength(150);

    rerender(
      <ChatBase {...baseProps} messages={messages} conversationId="conv-b" />,
    );

    expect(screen.getAllByTestId('chat-message')).toHaveLength(CHAT_RENDER_WINDOW);
  });
  it('resets the window when the transcript shrinks (reload)', () => {
    const { rerender } = render(
      <ChatBase {...baseProps} messages={makeMessages(150)} />,
    );

    fireEvent.click(screen.getByTestId('show-earlier-messages'));
    expect(screen.getAllByTestId('chat-message')).toHaveLength(150);

    rerender(<ChatBase {...baseProps} messages={makeMessages(90)} />);

    expect(screen.getAllByTestId('chat-message')).toHaveLength(90);
    expect(screen.queryByTestId('show-earlier-messages')).not.toBeInTheDocument();
  });
});

describe('ChatBase composer focus', () => {
  it('focuses the composer once loading settles', () => {
    render(<ChatBase {...baseProps} />);

    expect(messageInput()).toHaveFocus();
  });

  it('does not focus the composer while input is disabled', () => {
    const { rerender } = render(
      <ChatBase {...baseProps} loading={true} inputDisabled={true} />,
    );

    rerender(<ChatBase {...baseProps} loading={false} inputDisabled={true} />);

    // The approval modal blurs the composer on mount; refocusing here would
    // reopen the on-screen keyboard over the approval action row.
    expect(messageInput()).not.toHaveFocus();
    expect(messageInput()).toBeDisabled();
  });

  it('focuses again when the composer is re-enabled', () => {
    const { rerender } = render(<ChatBase {...baseProps} inputDisabled={true} />);

    expect(messageInput()).not.toHaveFocus();

    rerender(<ChatBase {...baseProps} inputDisabled={false} />);

    expect(messageInput()).toHaveFocus();
  });
});
