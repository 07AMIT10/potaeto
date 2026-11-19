import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  VISION_UPLOAD_PENDING_KEY,
  VISION_UPLOAD_PENDING_TTL_MS,
  clearUploadPending,
  isUploadPending,
  markUploadPending,
} from './upload-breadcrumb';

beforeEach(() => {
  localStorage.clear();
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.resetModules();
});

describe('vision upload breadcrumb', () => {
  it('survives a fresh module instance (a real process restart)', async () => {
    vi.resetModules();
    const first = await import('./upload-breadcrumb');
    first.markUploadPending(1_000);

    vi.resetModules();
    const second = await import('./upload-breadcrumb');

    expect(second.isUploadPending(2_000)).toBe(true);
    expect(second.VISION_UPLOAD_PENDING_KEY).toBe(VISION_UPLOAD_PENDING_KEY);
  });

  it('expires and deletes an entry after 10 minutes', () => {
    markUploadPending(1_000);

    expect(isUploadPending(1_000 + VISION_UPLOAD_PENDING_TTL_MS)).toBe(false);
    expect(localStorage.getItem(VISION_UPLOAD_PENDING_KEY)).toBeNull();
  });

  it('clears on demand', () => {
    markUploadPending();
    expect(isUploadPending()).toBe(true);

    clearUploadPending();

    expect(isUploadPending()).toBe(false);
    expect(localStorage.getItem(VISION_UPLOAD_PENDING_KEY)).toBeNull();
  });

  it('treats malformed storage as absent', () => {
    localStorage.setItem(VISION_UPLOAD_PENDING_KEY, 'not-json');

    expect(isUploadPending()).toBe(false);
    expect(localStorage.getItem(VISION_UPLOAD_PENDING_KEY)).toBeNull();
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

    expect(() => markUploadPending()).not.toThrow();
    expect(isUploadPending()).toBe(false);
    expect(() => clearUploadPending()).not.toThrow();
  });
});
