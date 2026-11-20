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
