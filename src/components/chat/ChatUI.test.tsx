import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { LocalDb } from '@/lib/core/db';
import { ChatUI } from '@/app/(app)/chat/[entityId]/ChatUI';

const mocks = vi.hoisted(() => ({
  chatStream: vi.fn(),
  listModels: vi.fn().mockResolvedValue({ models: [], activeModel: null }),
  sendNotification: vi.fn().mockResolvedValue(undefined),
}));

let testDb: LocalDb;

vi.mock('@/components/providers/CoreProvider', () => ({
  useCore: () => ({
    client: {
      chatStream: mocks.chatStream,
      listModels: mocks.listModels,
    },
    db: testDb,
    conversationId: 'conv-overflow-test',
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

vi.mock('@/lib/native/notifications', () => ({
  sendNotification: mocks.sendNotification,
}));

beforeEach(async () => {
  localStorage.clear();
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
  testDb = new LocalDb('test-chat-overflow');
  await Promise.all([testDb.messages.clear(), testDb.outbox.clear(), testDb.meta.clear()]);
});

afterEach(async () => {
  cleanup();
  if (testDb) {
    await testDb.delete();
  }
});

describe('ChatUI header overflow menu', () => {
  it('uses an opaque, scrollable mobile panel instead of a translucent blur', () => {
    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);

    const menu = screen.getByTestId('header-overflow-menu');

    // Mobile Android WebView does not render backdrop-filter reliably: the
    // menu must be opaque so the mascot cannot show through the rows.
    expect(menu).toHaveClass('bg-[var(--card)]');
    expect(menu).not.toHaveClass('backdrop-blur-xl');
    expect(menu).toHaveClass('sm:backdrop-blur-xl');

    // Long menus must scroll inside the viewport instead of covering the
    // CHAT TOOLS/Sound rows past the bottom edge.
    expect(menu).toHaveClass('overflow-y-auto');
    expect(menu).toHaveClass('overscroll-contain');
    expect(menu.className).toMatch(/max-h-\[/);
  });
});
