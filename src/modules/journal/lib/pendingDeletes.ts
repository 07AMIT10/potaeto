/**
 * Durable pending-delete queue for journal entries.
 *
 * A delete is only claimed successful once the server confirms it. When
 * the server delete fails (offline, 5xx), the entry id is persisted here
 * and retried on the next journal list load / successful sync via
 * {@link drainPendingDeletes} — the entry stays visible meanwhile rather
 * than pretending it is gone everywhere. Pattern mirrors the liveBubble
 * pending queue in `liveBubble.ts`.
 */

export const PENDING_DELETES_STORAGE_KEY = 'potaeto_journal_pending_deletes';

export interface PendingDeleteApi {
  deleteSession: (entryId: string) => Promise<unknown>;
}

type DeleteStorage = Pick<Storage, 'getItem' | 'setItem'>;

function deleteStorage(storage?: DeleteStorage | null): DeleteStorage | null {
  if (storage !== undefined) return storage;
  return typeof localStorage !== 'undefined' ? localStorage : null;
}

export function readPendingDeletes(storage?: DeleteStorage | null): string[] {
  const store = deleteStorage(storage);
  if (!store) return [];
  try {
    const raw = store.getItem(PENDING_DELETES_STORAGE_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw) as unknown;
    if (!Array.isArray(parsed)) return [];
    return [...new Set(parsed.filter((v): v is string => typeof v === 'string' && !!v))];
  } catch {
    return [];
  }
}

export function writePendingDeletes(
  ids: string[],
  storage?: DeleteStorage | null,
): void {
  const store = deleteStorage(storage);
  if (!store) return;
  try {
    store.setItem(PENDING_DELETES_STORAGE_KEY, JSON.stringify([...new Set(ids)]));
  } catch {
    // Persistence is best-effort; the next load simply has nothing to retry.
  }
}

/** Persist `entryId` for a later retry (deduped). */
export function enqueuePendingDelete(
  entryId: string,
  storage?: DeleteStorage | null,
): void {
  if (!entryId) return;
  writePendingDeletes([...readPendingDeletes(storage), entryId], storage);
}

/** Alias kept for callers that think in "add to the retry queue". */
export const addPendingDelete = enqueuePendingDelete;
export const queuePendingDelete = enqueuePendingDelete;

export function removePendingDelete(
  entryId: string,
  storage?: DeleteStorage | null,
): void {
  writePendingDeletes(
    readPendingDeletes(storage).filter((id) => id !== entryId),
    storage,
  );
}

/**
 * Attempt every queued server delete. Ids that delete successfully are
 * removed from the queue and returned; failures stay queued for the next
 * load/sync. One failure never blocks the remaining ids.
 */
export async function drainPendingDeletes(
  api: PendingDeleteApi | ((entryId: string) => Promise<unknown>),
  storage?: DeleteStorage | null,
): Promise<string[]> {
  const deleteSession =
    typeof api === 'function'
      ? api
      : (entryId: string) => api.deleteSession(entryId);
  const drained: string[] = [];
  const remaining: string[] = [];
  for (const entryId of readPendingDeletes(storage)) {
    try {
      await deleteSession(entryId);
      drained.push(entryId);
    } catch (err) {
      console.error(
        `journal: pending delete for entry ${entryId} failed; left queued for retry`,
        err,
      );
      remaining.push(entryId);
    }
  }
  writePendingDeletes(remaining, storage);
  return drained;
}
