/**
 * Network configuration and base URL resolution for Potaeto Core.
 *
 * Provides untethered operation across Web, Tauri Desktop, and Android WebView:
 * 1. Explicit argument / options.coreBaseUrl
 * 2. localStorage override ('potaeto_core_url')
 * 3. Tauri Companion environment default (Cloudflare tunnel or NEXT_PUBLIC_CORE_URL)
 * 4. Web browser fallback (relative /v1/* or NEXT_PUBLIC_CORE_URL)
 */

export const DEFAULT_REMOTE_CORE_URL = 'https://potaeto.example.com';

export function isTauriEnvironment(): boolean {
  if (typeof window === 'undefined') return false;
  return (
    window.location.origin.includes('tauri.localhost') ||
    window.location.origin.includes('tauri://') ||
    '__TAURI_INTERNALS__' in window
  );
}

export function resolveCoreBaseUrl(explicitUrl?: string): string {
  // 1. Explicit option passed into function or caller
  if (explicitUrl?.trim()) {
    return explicitUrl.trim().replace(/\/+$/, '');
  }

  // 2. localStorage override (set by user in settings or during pairing)
  if (typeof window !== 'undefined') {
    try {
      const custom = localStorage.getItem('potaeto_core_url');
      if (custom?.trim()) {
        return custom.trim().replace(/\/+$/, '');
      }
    } catch {
      // Storage access blocked or restricted
    }

    // 3. Tauri / Android Companion environment fallback
    if (isTauriEnvironment()) {
      const envUrl = process.env.NEXT_PUBLIC_CORE_URL?.trim();
      return (envUrl || DEFAULT_REMOTE_CORE_URL).replace(/\/+$/, '');
    }
  }

  // 4. Default web fallback (relative in production builds, env in dev)
  return (process.env.NEXT_PUBLIC_CORE_URL ?? '').trim().replace(/\/+$/, '');
}
