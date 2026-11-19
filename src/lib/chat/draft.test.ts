import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  CHAT_DRAFT_PREFIX,
  CHAT_DRAFT_TTL_MS,
  chatDraftKey,
  clearChatDraft,
  migrateChatDraft,
  readChatDraft,
  writeChatDraft,
} from './draft';

beforeEach(() => {
  localStorage.clear();
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe('chat draft', () => {
  it('round-trips text under a per-conversation key', () => {
    expect(chatDraftKey('conv-1')).toBe(`${CHAT_DRAFT_PREFIX}conv-1`);

    writeChatDraft('conv-1', 'half-written message', 1_000);

    expect(readChatDraft('conv-1', 2_000)).toBe('half-written message');
    expect(readChatDraft('conv-2', 2_000)).toBe('');
  });

  it('expires at 10 minutes and removes the key', () => {
    writeChatDraft('conv-1', 'stale text', 1_000);

    expect(readChatDraft('conv-1', 1_000 + CHAT_DRAFT_TTL_MS)).toBe('');
    expect(localStorage.getItem(chatDraftKey('conv-1'))).toBeNull();
  });

  it('clears on whitespace and on demand', () => {
    writeChatDraft('conv-1', 'typed', 1_000);
    writeChatDraft('conv-1', '   ', 2_000);
    expect(localStorage.getItem(chatDraftKey('conv-1'))).toBeNull();

    writeChatDraft('conv-1', 'typed again', 3_000);
    clearChatDraft('conv-1');
    expect(readChatDraft('conv-1', 4_000)).toBe('');
  });

  it('treats malformed storage as absent', () => {
    localStorage.setItem(chatDraftKey('conv-1'), '{broken');

    expect(readChatDraft('conv-1')).toBe('');
    expect(localStorage.getItem(chatDraftKey('conv-1'))).toBeNull();
  });

  it('never throws when storage is unavailable', () => {
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new Error('quota');
    });
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new Error('denied');
    });
    vi.spyOn(Storage.prototype, 'removeItem').mockImplementation(() => {
      throw new Error('denied');
    });

    expect(() => writeChatDraft('conv-1', 'text')).not.toThrow();
    expect(readChatDraft('conv-1')).toBe('');
    expect(() => clearChatDraft('conv-1')).not.toThrow();
  });

  it('moves a fresh entity draft to a late conversation id and removes the source', () => {
    writeChatDraft('e_potaeto', 'half-written message', 1_000);

    expect(migrateChatDraft('e_potaeto', 'conv-1', 2_000)).toBe(true);

    expect(readChatDraft('conv-1', 2_000)).toBe('half-written message');
    expect(localStorage.getItem(chatDraftKey('e_potaeto'))).toBeNull();
  });

  it('does not overwrite an existing target draft', () => {
    writeChatDraft('e_potaeto', 'entity text', 1_000);
    writeChatDraft('conv-1', 'conversation text', 1_000);

    expect(migrateChatDraft('e_potaeto', 'conv-1', 2_000)).toBe(false);

    expect(readChatDraft('conv-1', 2_000)).toBe('conversation text');
    expect(readChatDraft('e_potaeto', 2_000)).toBe('entity text');
  });
});
