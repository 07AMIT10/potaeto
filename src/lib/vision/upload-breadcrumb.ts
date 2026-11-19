/**
 * Upload-pending breadcrumb for the Vision HUD.
 *
 * Written before the system picker opens and cleared when it returns. It lives
 * in `localStorage` (not `sessionStorage`) so it survives a WebView renderer
 * kill; the timestamp makes a stale marker expire instead of nagging forever.
 * Every access is best-effort: private mode or a quota error must never break
 * the picker or the upload.
 */
export const VISION_UPLOAD_PENDING_KEY = 'potaeto_vision_upload_pending';
export const VISION_UPLOAD_PENDING_TTL_MS = 10 * 60 * 1000;

function getStorage(): Storage | null {
  try {
    if (typeof localStorage === 'undefined') return null;
    return localStorage;
  } catch {
    return null;
  }
}

export function markUploadPending(now: number = Date.now()): void {
  const storage = getStorage();
  if (!storage) return;
  try {
    storage.setItem(VISION_UPLOAD_PENDING_KEY, JSON.stringify({ at: now }));
  } catch {
    // Private mode may reject storage; the upload still works without the hint.
  }
}

export function isUploadPending(now: number = Date.now()): boolean {
  const storage = getStorage();
  if (!storage) return false;
  try {
    const raw = storage.getItem(VISION_UPLOAD_PENDING_KEY);
    if (!raw) return false;

    let at: unknown;
    try {
      at = (JSON.parse(raw) as { at?: unknown } | null)?.at;
    } catch {
      at = undefined;
    }
    if (typeof at !== 'number' || !Number.isFinite(at)) {
      storage.removeItem(VISION_UPLOAD_PENDING_KEY);
      return false;
    }
    if (at + VISION_UPLOAD_PENDING_TTL_MS <= now) {
      storage.removeItem(VISION_UPLOAD_PENDING_KEY);
      return false;
    }
    return true;
  } catch {
    return false;
  }
}

export function clearUploadPending(): void {
  const storage = getStorage();
  if (!storage) return;
  try {
    storage.removeItem(VISION_UPLOAD_PENDING_KEY);
  } catch {
    // Ignore storage failures.
  }
}
