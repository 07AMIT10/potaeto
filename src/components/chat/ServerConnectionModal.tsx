'use client';

import React, { useState, useEffect, useCallback } from 'react';
import { useCore } from '@/components/providers/CoreProvider';
import { DEFAULT_REMOTE_CORE_URL, resolveCoreBaseUrl } from '@/lib/core/config';

export interface ServerConnectionModalProps {
  isOpen: boolean;
  onClose: () => void;
}

interface TestDetails {
  version?: string;
  db?: string;
  uptimeSec?: number;
  error?: string;
}

export function ServerConnectionModal({ isOpen, onClose }: ServerConnectionModalProps) {
  const core = useCore();
  const serverUrl = core?.serverUrl || (typeof window !== 'undefined' ? localStorage.getItem('potaeto_core_url') : null) || resolveCoreBaseUrl();
  const online = core?.online ?? (typeof navigator === 'undefined' || navigator.onLine);

  const [inputUrl, setInputUrl] = useState<string>('');
  const [testStatus, setTestStatus] = useState<'idle' | 'testing' | 'success' | 'error'>('idle');
  const [latencyMs, setLatencyMs] = useState<number | null>(null);
  const [details, setDetails] = useState<TestDetails | null>(null);
  const [isSaving, setIsSaving] = useState(false);

  // Sync state whenever modal opens or active serverUrl changes
  useEffect(() => {
    if (isOpen) {
      const active = serverUrl || (typeof window !== 'undefined' ? localStorage.getItem('potaeto_core_url') : null) || resolveCoreBaseUrl();
      setInputUrl(active);
      setTestStatus('idle');
      setLatencyMs(null);
      setDetails(null);
      // Auto-test current active connection
      void testConnection(active);
    }
  }, [isOpen, serverUrl]);

  // Handle ESC key to close modal
  useEffect(() => {
    if (!isOpen) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [isOpen, onClose]);

  const testConnection = useCallback(async (urlToTest: string) => {
    const target = urlToTest.trim().replace(/\/+$/, '');
    if (!target) {
      setTestStatus('error');
      setDetails({ error: 'Please enter a valid server URL.' });
      return;
    }

    setTestStatus('testing');
    setLatencyMs(null);
    setDetails(null);

    const startTime = performance.now();
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 6000);

    try {
      const healthEndpoint = `${target}/v1/health`;
      const res = await fetch(healthEndpoint, {
        method: 'GET',
        headers: { Accept: 'application/json' },
        signal: controller.signal,
      });

      const elapsed = Math.round(performance.now() - startTime);
      setLatencyMs(elapsed);

      if (res.ok) {
        const data = await res.json().catch(() => ({}));
        setTestStatus('success');
        setDetails({
          version: data.version || '0.1.0',
          db: data.db || 'ok',
          uptimeSec: data.uptime_sec,
        });
      } else {
        setTestStatus('error');
        setDetails({ error: `Server responded with HTTP ${res.status}: ${res.statusText}` });
      }
    } catch (err: unknown) {
      const elapsed = Math.round(performance.now() - startTime);
      setLatencyMs(elapsed);
      setTestStatus('error');
      const msg = err instanceof Error && err.name === 'AbortError'
        ? 'Connection timed out after 6 seconds.'
        : (err instanceof Error ? err.message : 'Failed to reach server. Check network.');
      setDetails({ error: msg });
    } finally {
      clearTimeout(timeoutId);
    }
  }, []);

  const handleApply = async () => {
    setIsSaving(true);
    try {
      const trimmed = inputUrl.trim().replace(/\/+$/, '');
      if (core) {
        await core.setServerUrl(trimmed);
        await core.boot().catch(() => {
          // Hydration or offline fallback handled by provider
        });
      } else if (typeof window !== 'undefined') {
        try {
          if (trimmed) {
            localStorage.setItem('potaeto_core_url', trimmed);
          } else {
            localStorage.removeItem('potaeto_core_url');
          }
        } catch {
          // storage restricted
        }
      }
      onClose();
    } finally {
      setIsSaving(false);
    }
  };

  const setPreset = (presetUrl: string) => {
    setInputUrl(presetUrl);
    void testConnection(presetUrl);
  };

  if (!isOpen) return null;

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="server-settings-title"
      className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/60 backdrop-blur-xs animate-fade-in"
    >
      <div
        className="w-full max-w-md bg-[var(--card-bg)] text-[var(--foreground)] border border-[var(--card-border)] rounded-2xl shadow-2xl overflow-hidden flex flex-col"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="flex items-center justify-between px-4 py-3 border-b border-[var(--card-border)] bg-[var(--card-border)]/10">
          <div className="flex items-center gap-2">
            <span className="text-xl" aria-hidden>🌐</span>
            <div>
              <h2 id="server-settings-title" className="text-sm font-semibold">
                Server Connection Settings
              </h2>
              <p className="text-[11px] text-[var(--muted)]">
                Connect your Android app untethered over Wi-Fi or Internet
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close dialog"
            className="p-1 rounded-lg text-[var(--muted)] hover:text-[var(--foreground)] hover:bg-[var(--card-border)]/20 transition-colors"
          >
            ✕
          </button>
        </div>

        {/* Body */}
        <div className="p-4 space-y-4 text-xs overflow-y-auto max-h-[75vh]">
          {/* Current Connection Status Banner */}
          <div
            data-testid="connection-status-banner"
            className={`p-3 rounded-xl border flex items-start gap-2.5 transition-all ${
              testStatus === 'success'
                ? 'bg-emerald-500/10 border-emerald-500/30 text-emerald-800 dark:text-emerald-200'
                : testStatus === 'error'
                  ? 'bg-rose-500/10 border-rose-500/30 text-rose-800 dark:text-rose-200'
                  : testStatus === 'testing'
                    ? 'bg-amber-500/10 border-amber-500/30 text-amber-800 dark:text-amber-200'
                    : 'bg-black/5 dark:bg-white/5 border-[var(--card-border)] text-[var(--muted)]'
            }`}
          >
            <span className="text-base shrink-0 mt-0.5" aria-hidden>
              {testStatus === 'success' && '🟢'}
              {testStatus === 'error' && '🔴'}
              {testStatus === 'testing' && '⏳'}
              {testStatus === 'idle' && (online ? '⚪' : '⚠️')}
            </span>
            <div className="flex-1 min-w-0">
              <div className="flex items-center justify-between">
                <span className="font-semibold text-xs">
                  {testStatus === 'success' && 'Connected & Reachable'}
                  {testStatus === 'error' && 'Connection Failed'}
                  {testStatus === 'testing' && 'Testing Connection…'}
                  {testStatus === 'idle' && 'Connection Status'}
                </span>
                {latencyMs !== null && (
                  <span
                    data-testid="test-latency"
                    className="font-mono text-[10px] px-1.5 py-0.5 rounded bg-black/10 dark:bg-white/10"
                  >
                    {latencyMs}ms
                  </span>
                )}
              </div>
              <p className="mt-1 text-[11px] leading-relaxed break-words">
                {testStatus === 'success' && (
                  <>
                    Potaeto Core v{details?.version || '0.1.0'} is active (DB: {details?.db || 'ok'})
                    {details?.uptimeSec ? ` • Uptime: ${Math.round(details.uptimeSec / 60)}m` : ''}
                  </>
                )}
                {testStatus === 'error' && (details?.error || 'Could not connect to server.')}
                {testStatus === 'testing' && 'Pinging /v1/health endpoint…'}
                {testStatus === 'idle' && 'Click "Test Connection" to verify server availability.'}
              </p>
            </div>
          </div>

          {/* Server URL Input */}
          <div className="space-y-1.5">
            <label htmlFor="core-url-input" className="font-semibold text-xs block">
              Potaeto Core Server URL
            </label>
            <div className="flex gap-2">
              <input
                id="core-url-input"
                type="url"
                value={inputUrl}
                onChange={(e) => setInputUrl(e.target.value)}
                placeholder="https://potaeto.example.com or http://192.0.2.10:8080"
                className="input-field flex-1 text-xs font-mono py-2 px-3 rounded-xl border border-[var(--card-border)] bg-[var(--background)]"
                data-testid="core-url-input"
              />
              <button
                type="button"
                onClick={() => testConnection(inputUrl)}
                disabled={testStatus === 'testing' || !inputUrl.trim()}
                className="btn-secondary px-3 py-2 text-xs font-semibold shrink-0 rounded-xl"
                data-testid="test-connection-btn"
              >
                {testStatus === 'testing' ? 'Testing…' : 'Test'}
              </button>
            </div>
            <p className="text-[10px] text-[var(--muted)]">
              Untethered default uses the encrypted Cloudflare Tunnel. If on the same Wi-Fi, you can also enter your computer&apos;s LAN IP and port.
            </p>
          </div>

          {/* Quick Presets */}
          <div className="space-y-1.5">
            <span className="font-medium text-[11px] text-[var(--muted)] block">
              Quick Presets:
            </span>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-1.5">
              <button
                type="button"
                onClick={() => setPreset(DEFAULT_REMOTE_CORE_URL)}
                className="p-2 text-left rounded-xl border border-[var(--card-border)] hover:border-potato-400 bg-[var(--card)]/50 transition-all flex flex-col gap-0.5"
                data-testid="preset-tunnel-btn"
              >
                <span className="font-semibold text-[11px] text-potato-600 dark:text-potato-400">
                  ☁️ Cloudflare Tunnel (Untethered)
                </span>
                <span className="font-mono text-[9px] text-[var(--muted)] truncate">
                  {DEFAULT_REMOTE_CORE_URL}
                </span>
              </button>

              <button
                type="button"
                onClick={() => setPreset('http://127.0.0.1:8010')}
                className="p-2 text-left rounded-xl border border-[var(--card-border)] hover:border-potato-400 bg-[var(--card)]/50 transition-all flex flex-col gap-0.5"
                data-testid="preset-localhost-btn"
              >
                <span className="font-semibold text-[11px] text-[var(--foreground)]">
                  🔌 Localhost (USB / adb reverse)
                </span>
                <span className="font-mono text-[9px] text-[var(--muted)] truncate">
                  http://127.0.0.1:8010
                </span>
              </button>
            </div>
          </div>
        </div>

        {/* Footer */}
        <div className="p-3 bg-[var(--card-border)]/15 border-t border-[var(--card-border)] flex items-center justify-between gap-2">
          <button
            type="button"
            onClick={() => {
              setInputUrl('');
              void testConnection(DEFAULT_REMOTE_CORE_URL);
            }}
            className="text-[11px] text-[var(--muted)] hover:text-potato-600 underline underline-offset-2 transition-colors"
          >
            Reset to Default
          </button>

          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={onClose}
              className="btn-ghost px-3 py-1.5 rounded-xl text-xs"
            >
              Cancel
            </button>
            <button
              type="button"
              onClick={handleApply}
              disabled={isSaving}
              data-testid="save-reconnect-btn"
              className="btn-primary px-4 py-1.5 rounded-xl text-xs font-semibold shadow-xs"
            >
              {isSaving ? 'Connecting…' : 'Save & Reconnect'}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

/**
 * Top-bar Connection Indicator and Settings Trigger.
 */
export function ServerConnectionButton({
  onOpenSettings,
}: {
  onOpenSettings: () => void;
}) {
  const core = useCore();
  const online = core?.online ?? (typeof navigator === 'undefined' || navigator.onLine);
  const serverUrl = core?.serverUrl || resolveCoreBaseUrl();

  const activeUrl = serverUrl || '';
  const isTunnel = activeUrl.includes('example.com') || activeUrl.includes('cloudflare') || activeUrl.startsWith('https://');

  return (
    <button
      type="button"
      onClick={onOpenSettings}
      data-testid="open-server-settings-btn"
      title={`Server: ${serverUrl || 'Default'} (${online ? 'Connected' : 'Offline'}). Click to configure.`}
      aria-label="Server Connection Settings"
      className="text-[11px] font-medium bg-[var(--card-bg)] text-[var(--foreground)] border border-[var(--card-border)]/70 hover:border-potato-400 rounded-lg px-2 py-1 flex items-center gap-1.5 cursor-pointer transition-all shrink-0 shadow-2xs"
    >
      <span className="relative flex h-2 w-2">
        {online && (
          <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-emerald-400 opacity-75" />
        )}
        <span
          className={`relative inline-flex rounded-full h-2 w-2 ${
            online ? 'bg-emerald-500' : 'bg-rose-500'
          }`}
        />
      </span>
      <span className="text-xs shrink-0" aria-hidden>
        {isTunnel ? '☁️' : '🌐'}
      </span>
      <span className="hidden md:inline truncate max-w-[85px]">
        {isTunnel ? 'Cloud' : 'Server'}
      </span>
    </button>
  );
}
