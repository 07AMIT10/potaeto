/**
 * A tiny per-conversation composer draft.
 *
 * Only the current composer text is stored, with a timestamp and a 10-minute
 * TTL. This is not a draft-management feature: there is one entry per
 * conversation, expired entries are deleted on read, and any storage failure
 * degrades to "no draft" without breaking typing or send.
 */
export const CHAT_DRAFT_PREFIX = 'potaeto_chat_draft:';
export const CHAT_DRAFT_TTL_MS = 10 * 60 * 1000;

interface StoredDraft {
  text: string;
  at: number;
}

export function chatDraftKey(conversationId: string): string {
  return `${CHAT_DRAFT_PREFIX}${conversationId}`;
}

function getStorage(): Storage | null {
  try {
    if (typeof localStorage === 'undefined') return null;
    return localStorage;
  } catch {
    return null;
  }
}

export function readChatDraft(
  conversationId: string,
  now: number = Date.now(),
): string {
  const storage = getStorage();
  if (!storage) return '';
  const key = chatDraftKey(conversationId);
  try {
    const raw = storage.getItem(key);
    if (!raw) return '';

    let parsed: Partial<StoredDraft> | null = null;
    try {
      parsed = JSON.parse(raw) as Partial<StoredDraft> | null;
    } catch {
      parsed = null;
    }
    if (
      !parsed ||
      typeof parsed.text !== 'string' ||
      typeof parsed.at !== 'number' ||
      !Number.isFinite(parsed.at)
    ) {
      storage.removeItem(key);
      return '';
    }
    if (parsed.at + CHAT_DRAFT_TTL_MS <= now) {
      storage.removeItem(key);
      return '';
    }
    return parsed.text;
  } catch {
    return '';
  }
}

export function writeChatDraft(
  conversationId: string,
  text: string,
  now: number = Date.now(),
): void {
  if (!text.trim()) {
    clearChatDraft(conversationId);
    return;
  }
  const storage = getStorage();
  if (!storage) return;
  try {
    storage.setItem(chatDraftKey(conversationId), JSON.stringify({ text, at: now }));
  } catch {
    // Quota or private mode: keep typing, just do not persist.
  }
}

export function clearChatDraft(conversationId: string): void {
  const storage = getStorage();
  if (!storage) return;
  try {
    storage.removeItem(chatDraftKey(conversationId));
  } catch {
    // Ignore storage failures.
  }
}

/**
 * Move a draft written under a fallback id (the entity id used before the
 * conversation id is ready) to the real conversation id.
 *
 * The move only happens when the target has no fresh draft; an existing
 * conversation draft always wins. The source is removed only after a
 * successful move.
 */
export function migrateChatDraft(
  fromConversationId: string,
  toConversationId: string,
  now: number = Date.now(),
): boolean {
  if (fromConversationId === toConversationId) return false;
  if (readChatDraft(toConversationId, now)) return false;
  const text = readChatDraft(fromConversationId, now);
  if (!text) return false;
  writeChatDraft(toConversationId, text, now);
  clearChatDraft(fromConversationId);
  return true;
}
