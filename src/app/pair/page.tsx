'use client';

import { useState } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import {
  CoreProvider,
  coreBaseUrl,
  DEFAULT_REMOTE_CORE_URL,
  rememberPairedDeviceToken,
} from '@/components/providers/CoreProvider';
import { StorageStatus } from '@/components/storage/StorageStatus';
import { ServerConnectionModal } from '@/components/chat/ServerConnectionModal';

/**
 * Device pairing: exchange the server-printed single-use code for an HttpOnly
 * device cookie. `POST /v1/auth/pair` sets the cookie itself; the browser never
 * sees a long-lived bearer token.
 */
export default function PairPage() {
  const router = useRouter();
  const [code, setCode] = useState('');
  const [deviceName, setDeviceName] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [isServerSettingsOpen, setIsServerSettingsOpen] = useState(false);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!code.trim() || !deviceName.trim()) return;
    setLoading(true);
    setError(null);
    try {
      const baseUrl = coreBaseUrl();
      const response = await fetch(`${baseUrl}/v1/auth/pair`, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          code: code.trim(),
          device_name: deviceName.trim(),
        }),
      });
      if (!response.ok) {
        setError(
          response.status === 401
            ? 'That pairing code is invalid or has expired. Create a new code and try again.'
            : `Pairing failed (HTTP ${response.status}). Please try again.`,
        );
        return;
      }
      if (typeof response.json === 'function') {
        const data = await response.json().catch(() => null);
        if (data?.token && typeof window !== 'undefined') {
          // The pair request went to `baseUrl`, so scope the token to that
          // server. Anything else would leak the bearer token on a later
          // server switch.
          rememberPairedDeviceToken(baseUrl, data.token);
        }
      }
      router.push('/chat');
    } catch {
      setError('Could not reach the Potaeto core. Check the server connection and try again.');
    } finally {
      setLoading(false);
    }
  };

  const activeUrl = coreBaseUrl() || DEFAULT_REMOTE_CORE_URL;

  return (
    <main className="min-h-screen flex flex-col items-center justify-center px-4 sm:px-6 py-8 pt-safe pb-safe">
      <div className="w-full max-w-sm space-y-6 sm:space-y-8 animate-fade-in my-auto">
        <div className="text-center space-y-2">
          <Link href="/" className="text-3xl font-bold text-potato-600 inline-block hover:opacity-90 transition-opacity">
            Potaeto
          </Link>
          <h1 className="text-xl font-semibold">Pair this device</h1>
          <p className="text-sm text-[var(--muted)] leading-relaxed">
            Create a code on the server with{' '}
            <code className="whitespace-nowrap px-1.5 py-0.5 rounded bg-black/5 dark:bg-white/10 font-mono text-xs">python -m app.cli pair</code>, then enter it
            here. Codes are single-use and expire after five minutes.
          </p>
        </div>

        <form onSubmit={submit} className="card p-6 space-y-4">
          <div>
            <label htmlFor="code" className="label">
              Pairing code
            </label>
            <input
              id="code"
              name="code"
              value={code}
              onChange={(event) => setCode(event.target.value)}
              autoComplete="one-time-code"
              autoCapitalize="none"
              spellCheck={false}
              required
              className="input-field"
              placeholder="32-character code"
            />
          </div>
          <div>
            <label htmlFor="device_name" className="label">
              Device name
            </label>
            <input
              id="device_name"
              name="device_name"
              value={deviceName}
              onChange={(event) => setDeviceName(event.target.value)}
              required
              className="input-field"
              placeholder="phone, laptop, …"
            />
          </div>

          {error && (
            <div
              role="alert"
              className="card border-red-200 dark:border-red-800 bg-red-50 dark:bg-red-900/20 p-3 text-sm text-red-700 dark:text-red-300 space-y-2"
            >
              <div>{error}</div>
              <button
                type="button"
                onClick={() => setIsServerSettingsOpen(true)}
                className="text-xs font-semibold underline underline-offset-2 hover:opacity-80 block"
              >
                🌐 Configure Server Connection
              </button>
            </div>
          )}

          <button
            type="submit"
            disabled={loading || !code.trim() || !deviceName.trim()}
            className="btn-primary w-full"
          >
            {loading ? 'Pairing…' : 'Pair device'}
          </button>
        </form>

        <section aria-labelledby="server-connection-heading" className="card p-4 space-y-2">
          <div className="flex items-center justify-between">
            <h2 id="server-connection-heading" className="text-xs font-semibold flex items-center gap-1.5">
              <span>🌐</span> Server Connection
            </h2>
            <button
              type="button"
              onClick={() => setIsServerSettingsOpen(true)}
              className="btn-ghost text-xs text-potato-600 font-semibold px-2 py-0.5 rounded-lg border border-[var(--card-border)] hover:bg-potato-500/10"
              data-testid="pair-server-settings-btn"
            >
              Configure
            </button>
          </div>
          <p className="text-[11px] text-[var(--muted)] truncate font-mono bg-black/5 dark:bg-white/5 px-2 py-1 rounded-md">
            {activeUrl}
          </p>
        </section>

        <section aria-labelledby="storage-sync-heading" className="card p-6 space-y-4">
          <h2 id="storage-sync-heading" className="text-base font-semibold">
            Storage &amp; Sync
          </h2>
          <StorageStatus />
        </section>

        <p className="text-center text-sm text-[var(--muted)]">
          <Link href="/" className="text-potato-600 hover:underline">
            Back home
          </Link>
        </p>

        <ServerConnectionModal
          isOpen={isServerSettingsOpen}
          onClose={() => setIsServerSettingsOpen(false)}
        />
      </div>
    </main>
  );
}
