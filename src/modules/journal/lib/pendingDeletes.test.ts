import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  PENDING_DELETES_STORAGE_KEY,
  drainPendingDeletes,
  enqueuePendingDelete,
  readPendingDeletes,
} from './pendingDeletes';

describe('pending journal deletes', () => {
  beforeEach(() => localStorage.clear());

  it('persists queued entry ids and dedupes them', () => {
    enqueuePendingDelete('e1');
    enqueuePendingDelete('e1');
    enqueuePendingDelete('e2');

    expect(readPendingDeletes()).toEqual(['e1', 'e2']);
    expect(JSON.parse(localStorage.getItem(PENDING_DELETES_STORAGE_KEY) ?? '[]')).toEqual([
      'e1',
      'e2',
    ]);
  });

  it('drain deletes each queued id and empties the queue on success', async () => {
    enqueuePendingDelete('e1');
    enqueuePendingDelete('e2');
    const api = { deleteSession: vi.fn(async () => undefined) };

    const drained = await drainPendingDeletes(api);

    expect(api.deleteSession).toHaveBeenCalledWith('e1');
    expect(api.deleteSession).toHaveBeenCalledWith('e2');
    expect(drained).toEqual(['e1', 'e2']);
    expect(readPendingDeletes()).toEqual([]);
  });

  it('drain keeps ids whose delete fails and still attempts the rest', async () => {
    enqueuePendingDelete('bad');
    enqueuePendingDelete('good');
    const api = {
      deleteSession: vi.fn(async (id: string) => {
        if (id === 'bad') throw new Error('still offline');
      }),
    };

    const drained = await drainPendingDeletes(api);

    expect(drained).toEqual(['good']);
    expect(readPendingDeletes()).toEqual(['bad']);
  });

  it('drain with an empty queue calls nothing', async () => {
    const api = { deleteSession: vi.fn(async () => undefined) };
    await expect(drainPendingDeletes(api)).resolves.toEqual([]);
    expect(api.deleteSession).not.toHaveBeenCalled();
  });
});
