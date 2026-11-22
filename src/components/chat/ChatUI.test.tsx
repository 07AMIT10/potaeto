import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { LocalDb } from '@/lib/core/db';
import { ChatUI } from '@/app/(app)/chat/[entityId]/ChatUI';

const mocks = vi.hoisted(() => ({
  chatStream: vi.fn(),
  listModels: vi.fn().mockResolvedValue({ models: [], activeModel: null }),
  getPendingApprovals: vi.fn().mockResolvedValue([]),
  resolveApproval: vi.fn().mockResolvedValue({}),
  sendNotification: vi.fn().mockResolvedValue(undefined),
}));

let testDb: LocalDb;

vi.mock('@/components/providers/CoreProvider', () => {
  // A stable client instance: ChatUI re-runs effects keyed on `client`, and a
  // fresh object per render would make the pending-approval poll loop.
  const client = {
    chatStream: mocks.chatStream,
    listModels: mocks.listModels,
    getPendingApprovals: mocks.getPendingApprovals,
    resolveApproval: mocks.resolveApproval,
  };
  return {
    useCore: () => ({
      client,
      db: testDb,
      conversationId: 'conv-overflow-test',
      syncVersion: 0,
      online: true,
    }),
  };
});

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
  mocks.getPendingApprovals.mockReset().mockResolvedValue([]);
  mocks.resolveApproval.mockReset().mockResolvedValue({});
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

describe('ChatUI approval modal', () => {
  it('lets the user dismiss a pending approval without resolving it', async () => {
    mocks.getPendingApprovals.mockResolvedValue([
      {
        id: 'appr_1',
        tool_name: 'run_command',
        arguments: { command: 'pwd' },
        expires_at: Date.now() / 1000 + 120,
      },
    ]);

    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);

    expect(await screen.findByText('Action Approval Required')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /^later$/i }));

    expect(screen.queryByText('Action Approval Required')).toBeNull();
    expect(mocks.resolveApproval).not.toHaveBeenCalled();
  });
});
