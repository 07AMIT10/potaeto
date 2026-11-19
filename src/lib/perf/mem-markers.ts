/**
 * Memory lifecycle markers for the renderer-memory protocol.
 *
 * Every marker goes through `console.warn` so Android logcat keeps it at the
 * warning level, where the WebView is least likely to drop it, and
 * `scripts/qa-webview-mem.sh` can filter `POTAETO_MEM` lines. Markers are
 * diagnostic only: a broken console must never break the caller.
 */
export function memMark(event: string, detail?: string | number): void {
  try {
    console.warn(`[POTAETO_MEM] ${event}${detail === undefined ? '' : `:${detail}`}`);
  } catch {
    // A closed console must never break the caller.
  }
}
