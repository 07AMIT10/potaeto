import { cleanup, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ChatBase, type ChatBaseProps } from '@/components/chat/ChatBase';
import type { MovementCard } from '@/modules/movement/lib/types';
import { MovementRouteCard } from './MovementRouteCard';

const card: MovementCard = {
  type: 'movement_route',
  activityId: 'act_1',
  title: 'Morning loop',
  subtitle: '2026-11-22 · 4.20 km · 52 min',
  href: '/movement/session?id=act_1',
};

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

beforeEach(() => {
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
});

afterEach(() => {
  cleanup();
});

describe('MovementRouteCard', () => {
  it('renders the route title, subtitle, and an in-app link to the session', () => {
    render(<MovementRouteCard card={card} />);

    const link = screen.getByRole('link', { name: /morning loop/i });
    expect(link).toHaveAttribute('href', '/movement/session?id=act_1');
    // Never escape the Tauri shell.
    expect(link).not.toHaveAttribute('target');
    expect(screen.getByText(card.subtitle)).toBeInTheDocument();
    expect(screen.getByText(/view route/i)).toBeInTheDocument();
  });

  it('keeps the compact voice variant tappable and free of map data', () => {
    render(<MovementRouteCard card={card} compact />);

    const link = screen.getByRole('link', { name: /morning loop/i });
    expect(link).toHaveAttribute('href', card.href);
    expect(link).not.toHaveAttribute('target');
    expect(screen.getByText(card.subtitle)).toBeInTheDocument();
    // The payload carries no coordinates, and the card renders no map.
    expect(document.querySelector('canvas')).toBeNull();
    expect(document.querySelector('svg.map')).toBeNull();
  });
});

describe('ChatBase route cards', () => {
  it('renders cards under the assistant bubble', () => {
    render(
      <ChatBase
        {...baseProps}
        messages={[{ role: 'model', parts: 'You walked 4.2 km.', cards: [card] }]}
      />,
    );

    const row = screen.getByTestId('chat-message');
    const link = within(row).getByRole('link', { name: /morning loop/i });
    expect(link).toHaveAttribute('href', card.href);

    const body = within(row).getByTestId('chat-message-body');
    // The card is a sibling after the bubble, not stuffed inside the text.
    expect(body).not.toContainElement(link);
    expect(row.querySelector('[data-testid="chat-message-cards"]')).toContainElement(link);
  });

  it('renders no card container for a message without cards', () => {
    render(<ChatBase {...baseProps} messages={[{ role: 'model', parts: 'No walk today.' }]} />);

    expect(screen.queryByTestId('chat-message-cards')).not.toBeInTheDocument();
  });
});
