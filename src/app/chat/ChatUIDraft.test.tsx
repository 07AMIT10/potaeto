import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { LocalDb } from '@/lib/core/db';
import { ChatUI } from '../(app)/chat/[entityId]/ChatUI';
import {
  CHAT_DRAFT_TTL_MS,
  chatDraftKey,
  readChatDraft,
  writeChatDraft,
} from '@/lib/chat/draft';

const mocks = vi.hoisted(() => ({
  chatStream: vi.fn(),
  listModels: vi.fn().mockResolvedValue({ models: [], activeModel: null }),
  sendNotification: vi.fn().mockResolvedValue(undefined),
  state: { conversationId: 'conv-test-1' as string | null },
}));

let testDb: LocalDb;

vi.mock('@/components/providers/CoreProvider', () => ({
  useCore: () => ({
    client: {
      chatStream: mocks.chatStream,
      listModels: mocks.listModels,
    },
    db: testDb,
    conversationId: mocks.state.conversationId,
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
  mocks.state.conversationId = 'conv-test-1';
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
  mocks.chatStream.mockReset();
  mocks.chatStream.mockImplementation(async function* () {
    yield { type: 'token', data: { text: 'reply' } };
    yield { type: 'done', data: { message_id: 'asst-1' } };
  });
  mocks.listModels.mockResolvedValue({ models: [], activeModel: null });

  testDb = new LocalDb('test-chat-ui-draft');
  await Promise.all([testDb.messages.clear(), testDb.outbox.clear(), testDb.meta.clear()]);
});

afterEach(async () => {
  cleanup();
  if (testDb) {
    await testDb.delete();
  }
});

function renderChat() {
  return render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);
}

describe('ChatUI composer draft', () => {
  it('restores an unexpired draft for the current conversation on mount', async () => {
    writeChatDraft('conv-test-1', 'half-written message');

    renderChat();

    const input = await screen.findByPlaceholderText(/message potaeto/i);
    await waitFor(() => expect(input).toHaveValue('half-written message'));
  });

  it('drops an expired draft and removes its key', async () => {
    localStorage.setItem(
      chatDraftKey('conv-test-1'),
      JSON.stringify({ text: 'stale text', at: Date.now() - CHAT_DRAFT_TTL_MS - 1_000 }),
    );

    renderChat();

    const input = await screen.findByPlaceholderText(/message potaeto/i);
    await waitFor(() => expect(input).toHaveValue(''));
    expect(localStorage.getItem(chatDraftKey('conv-test-1'))).toBeNull();
  });

  it('saves the draft while typing and clears it on send', async () => {
    renderChat();

    const input = await screen.findByPlaceholderText(/message potaeto/i);
    fireEvent.change(input, { target: { value: 'send me' } });

    await waitFor(() => expect(readChatDraft('conv-test-1')).toBe('send me'));

    fireEvent.click(screen.getByRole('button', { name: /^send$/i }));

    await waitFor(() => expect(localStorage.getItem(chatDraftKey('conv-test-1'))).toBeNull());
    // Let the background turn finish before the database is deleted.
    await waitFor(async () => expect(await testDb.messages.count()).toBe(2));
  });

  it('falls back to the entity id when the conversation id is not ready', async () => {
    mocks.state.conversationId = null;
    writeChatDraft('e_potaeto', 'entity draft');

    renderChat();

    const input = await screen.findByPlaceholderText(/message potaeto/i);
    await waitFor(() => expect(input).toHaveValue('entity draft'));
  });

  it('moves the entity draft to the conversation id when it arrives late', async () => {
    mocks.state.conversationId = null;
    const { rerender } = renderChat();

    const input = await screen.findByPlaceholderText(/message potaeto/i);
    fireEvent.change(input, { target: { value: 'typed before the id' } });
    await waitFor(() =>
      expect(readChatDraft('e_potaeto')).toBe('typed before the id'),
    );

    mocks.state.conversationId = 'conv-late';
    rerender(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);

    await waitFor(() => expect(readChatDraft('conv-late')).toBe('typed before the id'));
    expect(localStorage.getItem(chatDraftKey('e_potaeto'))).toBeNull();
  });
});
