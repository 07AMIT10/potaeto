import React from 'react';
import { cleanup, render, screen } from '@testing-library/react';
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
