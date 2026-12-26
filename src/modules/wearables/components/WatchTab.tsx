'use client';

import { memo, useMemo, useState } from 'react';
import type { WearablesApi } from '@/modules/wearables/lib/api';
import type {
  WearableCommand,
  WearableDeviceInfo,
  WearableInventoryRecord,
  WearablesOverview,
} from '@/modules/wearables/lib/types';
import { DeviceConfigPanel } from './DeviceConfigPanel';
import {
  HAPTIC_PATTERNS,
  agoSuffix,
  commandParamLabel,
  commandStatus,
  formatShortTimestamp,
  inSuffix,
  isLivePending,
  parseInstantMs,
  useNowMs,
} from './helpers';

const ACTIVE_DEVICE_WINDOW_MS = 30 * 24 * 60 * 60 * 1000;
const COMMAND_PREVIEW_COUNT = 3;

export interface WatchTabProps {
  api: WearablesApi;
  overview: WearablesOverview | null;
  loading: boolean;
  error: string | null;
  selectedDeviceId: string;
  onSelectDevice: (deviceId: string) => void;
  onRefresh: () => void | Promise<void>;
  onConfigSaved?: () => void;
  pairCode: { code: string; expiresAt: number } | null;
  copiedPair: boolean;
  pairingSnippet: string | null;
  actionStatus: string | null;
  onMintPairCode: () => void | Promise<void>;
  onCopyPairing: () => void | Promise<void>;
  dispatching: boolean;
  promptText: string;
  onPromptTextChange: (value: string) => void;
  promptOptionsRaw: string;
  onPromptOptionsChange: (value: string) => void;
  onSendHaptic: (patternId: string) => void | Promise<void>;
  onSendPrompt: () => void | Promise<void>;
}

const CommandRow = memo(function CommandRow({ command }: { command: WearableCommand }) {
  const nowMs = useNowMs(30_000);
  const status = commandStatus(command, nowMs);
  const issuedMs = parseInstantMs(command.issued_at);
  const expiresMs = parseInstantMs(command.expires_at);
  const ackedMs = parseInstantMs(command.acked_at);
  const timeParts: string[] = [];
  if (issuedMs !== null) timeParts.push(`issued ${agoSuffix(issuedMs, nowMs)}`);
  if (expiresMs !== null) {
    timeParts.push(
      expiresMs > nowMs
        ? `expires ${inSuffix(expiresMs, nowMs)}`
        : `expired ${agoSuffix(expiresMs, nowMs)}`,
    );
  }
  if (ackedMs !== null) timeParts.push(`acked ${agoSuffix(ackedMs, nowMs)}`);

  const statusTone =
    status === 'acked'
      ? 'border-emerald-500/40 text-emerald-700 dark:text-emerald-300 bg-emerald-500/10'
      : status === 'expired'
        ? 'border-amber-500/40 text-amber-700 dark:text-amber-300 bg-amber-500/10'
        : status === 'rejected'
          ? 'border-red-400/50 text-red-600 dark:text-red-400 bg-red-500/10'
          : 'border-sky-500/40 text-sky-700 dark:text-sky-300 bg-sky-500/10';

  return (
    <div className="p-2.5 rounded-lg border border-[var(--card-border)]">
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <span className="font-medium">{command.action}</span>{' '}
          <span className="text-[var(--muted)] break-words">{commandParamLabel(command)}</span>
          {command.result && (
            <div className="text-[11px] text-emerald-600 dark:text-emerald-400">
              Reply:{' '}
              {String(command.result.choice ?? command.result.detail ?? JSON.stringify(command.result))}
            </div>
          )}
        </div>
        <span
          className={`inline-flex shrink-0 items-center rounded-full border px-2 py-0.5 text-[10px] font-medium uppercase tracking-wide ${statusTone}`}
        >
          {status}
        </span>
      </div>
      <p className="text-[11px] text-[var(--muted)] mt-0.5">
        <time dateTime={command.issued_at} title={command.issued_at}>
          {formatShortTimestamp(issuedMs ?? command.issued_at)}
        </time>
        {timeParts.length > 0 && ` · ${timeParts.join(' · ')}`}
      </p>
    </div>
  );
});

function isRecentlySeen(device: WearableDeviceInfo, cutoffMs: number): boolean {
  const lastSeenMs = parseInstantMs(device.last_seen);
  return lastSeenMs !== null && lastSeenMs >= cutoffMs;
}

export function WatchTab({
  api,
  overview,
  loading,
  error,
  selectedDeviceId,
  onSelectDevice,
  onRefresh,
  onConfigSaved,
  pairCode,
  copiedPair,
  pairingSnippet,
  actionStatus,
  onMintPairCode,
  onCopyPairing,
  dispatching,
  promptText,
  onPromptTextChange,
  promptOptionsRaw,
  onPromptOptionsChange,
  onSendHaptic,
  onSendPrompt,
}: WatchTabProps) {
  const [showAllDevices, setShowAllDevices] = useState(false);
  const [showAllCommands, setShowAllCommands] = useState(false);
  const nowMs = useNowMs(60_000);

  const inventoryByDevice = useMemo(() => {
    const map = new Map<string, WearableInventoryRecord>();
    for (const record of overview?.inventories ?? []) {
      map.set(record.device_id, record);
    }
    return map;
  }, [overview?.inventories]);

  const eligibleDevices = useMemo(() => {
    if (!overview) return [];
    const cutoffMs = nowMs - ACTIVE_DEVICE_WINDOW_MS;
    return overview.devices.filter(
      (device) =>
        device.id === selectedDeviceId ||
        inventoryByDevice.has(device.id) ||
        isRecentlySeen(device, cutoffMs),
    );
  }, [overview, inventoryByDevice, selectedDeviceId, nowMs]);

  const hiddenDeviceCount = overview
    ? overview.devices.length - eligibleDevices.length
    : 0;
  const visibleDevices = showAllDevices ? (overview?.devices ?? []) : eligibleDevices;

  const inv = inventoryByDevice.get(selectedDeviceId);
  const selectedDevice = overview?.devices.find((d) => d.id === selectedDeviceId);
  const selectedLastSeenMs = selectedDevice ? parseInstantMs(selectedDevice.last_seen) : null;

  const commands = overview?.commands ?? [];
  const pendingCommandCount = commands.filter((c) => isLivePending(c, nowMs)).length;
  const visibleCommands = showAllCommands
    ? commands
    : commands.slice(0, COMMAND_PREVIEW_COUNT);

  return (
    <div className="space-y-6">
      <section className="card p-5 space-y-4" aria-label="Watch node status and pairing">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="font-semibold text-base text-[var(--foreground)]">
            Watch Edge Node Status
          </h2>
          <button
            type="button"
            onClick={() => void onRefresh()}
            className="btn-ghost text-xs px-2.5 py-1.5 min-h-[44px] sm:min-h-[32px]"
          >
            Refresh
          </button>
        </div>

        {loading && !overview ? (
          <p className="text-sm text-[var(--muted)]" role="status">
            Loading watch state…
          </p>
        ) : overview ? (
          <>
            {overview.devices.length > 0 && (
              <div className="space-y-1.5">
                <label
                  htmlFor="watch-target-device"
                  className="block text-xs font-medium text-[var(--foreground)]"
                >
                  Target wearable device
                </label>
                <select
                  id="watch-target-device"
                  aria-label="Target wearable device"
                  value={selectedDeviceId}
                  onChange={(e) => onSelectDevice(e.target.value)}
                  className="w-full min-h-[44px] text-sm rounded-lg px-2.5 py-2 bg-[var(--card)] border border-[var(--card-border)] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-potato-500"
                >
                  {visibleDevices.map((d) => (
                    <option key={d.id} value={d.id}>
                      {d.name || d.id}
                    </option>
                  ))}
                </select>
                {hiddenDeviceCount > 0 && (
                  <label className="inline-flex items-center gap-2 min-h-[44px] text-[11px] text-[var(--muted)] cursor-pointer">
                    <input
                      type="checkbox"
                      checked={showAllDevices}
                      onChange={(e) => setShowAllDevices(e.target.checked)}
                      className="h-4 w-4 cursor-pointer accent-potato-500 rounded focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-potato-500"
                    />
                    <span>Show all paired devices ({overview.devices.length})</span>
                  </label>
                )}
              </div>
            )}

            {!selectedDeviceId ? (
              <p className="text-xs text-[var(--muted)]">
                No wearable device paired yet. Mint a pairing code below to get started.
              </p>
            ) : (
              <>
                <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 text-xs">
                  <div className="min-w-0">
                    <span className="text-[var(--muted)] block">Active Watch</span>
                    <span className="font-semibold block break-words">
                      {selectedDevice?.name || selectedDevice?.id || selectedDeviceId}
                    </span>
                    <span className="text-[11px] text-[var(--muted)] block">
                      {selectedLastSeenMs !== null
                        ? `Last seen ${formatShortTimestamp(selectedLastSeenMs)}`
                        : 'Not seen yet'}
                    </span>
                  </div>
                  {inv && (
                    <>
                      <div>
                        <span className="text-[var(--muted)] block">Runtime SDK / App</span>
                        <span className="font-semibold">
                          API {inv.inventory.os_sdk ?? '—'} · v{inv.inventory.app_version ?? '—'}
                        </span>
                      </div>
                      <div>
                        <span className="text-[var(--muted)] block">Last Battery</span>
                        <span className="font-semibold">
                          {inv.inventory.battery?.pct != null
                            ? `${inv.inventory.battery.pct}%`
                            : '—'}
                        </span>
                      </div>
                      <div>
                        <span className="text-[var(--muted)] block">Sensors / Storage</span>
                        <span className="font-semibold">
                          {inv.inventory.sensor_count ?? '—'} sensors ·{' '}
                          {inv.inventory.data_avail_bytes
                            ? `${Math.round(inv.inventory.data_avail_bytes / (1024 * 1024))} MB free`
                            : '—'}
                        </span>
                      </div>
                    </>
                  )}
                </div>
                {!inv && (
                  <p className="text-xs text-[var(--muted)]">
                    No inventory reported yet for this device — sync from the watch app to
                    populate battery, OS, and storage.
                  </p>
                )}
              </>
            )}
          </>
        ) : (
          <p className="text-xs text-[var(--muted)]">Watch state unavailable.</p>
        )}

        <details className="rounded-lg border border-[var(--card-border)] bg-black/5 dark:bg-white/5 p-3">
          <summary className="cursor-pointer font-medium text-xs text-[var(--foreground)] min-h-[44px] sm:min-h-0 flex items-center">
            Pair a new watch
          </summary>
          <div className="space-y-2 pt-2">
            <div className="flex flex-wrap items-center gap-2">
              <button
                type="button"
                onClick={() => void onMintPairCode()}
                className="btn-primary text-xs px-3 py-1.5"
              >
                Mint Watch Pairing Code
              </button>
              {pairCode && (
                <code className="text-xs px-2 py-1 rounded bg-black/10 dark:bg-white/10 font-mono break-all">
                  {pairCode.code}
                </code>
              )}
              {pairCode && (
                <button
                  type="button"
                  onClick={() => void onCopyPairing()}
                  className="btn-secondary text-xs px-2.5 py-1.5"
                >
                  {copiedPair ? 'Copied' : pairingSnippet ? 'Copy pairing command' : 'Copy code'}
                </button>
              )}
            </div>
            {pairingSnippet && (
              <pre className="text-[11px] p-2 rounded bg-black/5 dark:bg-white/5 overflow-x-auto">
                {pairingSnippet}
              </pre>
            )}
          </div>
        </details>

        {actionStatus && (
          <p role="status" aria-live="polite" className="text-xs text-potato-600 dark:text-potato-400">
            {actionStatus}
          </p>
        )}
      </section>

      <DeviceConfigPanel
        api={api}
        selectedDeviceId={selectedDeviceId}
        overviewStatus={overview?.device_configs?.find((c) => c.device_id === selectedDeviceId)}
        onSaved={onConfigSaved}
      />

      <section className="card p-4 space-y-2" aria-label="Recent wrist commands and replies">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="font-semibold text-sm text-[var(--foreground)]">
            Recent Wrist Commands &amp; Replies
          </h2>
          <p role="status" aria-live="polite" className="text-[11px] text-[var(--muted)]">
            {pendingCommandCount > 0
              ? `${pendingCommandCount} pending command${pendingCommandCount === 1 ? '' : 's'}`
              : overview && overview.commands.length > 0
                ? 'No pending commands'
                : ''}
          </p>
        </div>
        {loading && !overview ? (
          <div aria-busy="true">
            <p role="status" className="text-xs text-[var(--muted)]">
              Loading commands…
            </p>
          </div>
        ) : error && !overview ? (
          <p className="text-xs text-[var(--muted)]">
            Couldn&apos;t load commands. Use Retry above to try again.
          </p>
        ) : commands.length > 0 ? (
          <>
            <div className="space-y-1.5 text-xs">
              {visibleCommands.map((c) => (
                <CommandRow key={c.id} command={c} />
              ))}
            </div>
            {commands.length > COMMAND_PREVIEW_COUNT && (
              <button
                type="button"
                aria-expanded={showAllCommands}
                onClick={() => setShowAllCommands((open) => !open)}
                className="btn-ghost text-xs px-2.5 py-1.5 min-h-[44px] sm:min-h-[32px]"
              >
                {showAllCommands ? 'Show fewer' : `Show all (${commands.length})`}
              </button>
            )}
          </>
        ) : (
          <p className="text-xs text-[var(--muted)]">No downlink commands sent yet.</p>
        )}
      </section>

      <details className="card p-4">
        <summary className="cursor-pointer font-semibold text-sm text-[var(--foreground)] min-h-[44px] sm:min-h-0 flex items-center">
          Developer tools · Haptics &amp; Prompts
        </summary>
        <section
          className="space-y-3 pt-4"
          aria-label="Wrist actuators and prompts"
        >
          <h2 className="font-semibold text-base text-[var(--foreground)]">
            Wrist Actuators &amp; Prompts
          </h2>

          {!selectedDeviceId && (
            <p className="text-xs text-[var(--muted)]">
              Select a wearable device to enable actuator commands.
            </p>
          )}

          <div className="flex flex-wrap gap-1.5">
            {HAPTIC_PATTERNS.map((p) => (
              <button
                key={p.id}
                type="button"
                disabled={dispatching || !selectedDeviceId}
                onClick={() => void onSendHaptic(p.id)}
                className="btn-secondary text-xs px-2.5 py-1.5 disabled:opacity-40"
              >
                {p.label}
              </button>
            ))}
          </div>

          <div className="space-y-2 pt-1">
            <input
              type="text"
              aria-label="Wrist prompt text"
              value={promptText}
              onChange={(e) => onPromptTextChange(e.target.value)}
              className="w-full text-xs px-2.5 py-1.5 rounded-lg bg-[var(--card)] border border-[var(--card-border)]"
              placeholder="Prompt text for the watch"
            />
            <div className="flex gap-2">
              <input
                type="text"
                aria-label="Prompt options"
                value={promptOptionsRaw}
                onChange={(e) => onPromptOptionsChange(e.target.value)}
                className="flex-1 text-xs px-2.5 py-1.5 rounded-lg bg-[var(--card)] border border-[var(--card-border)]"
                placeholder="Comma-separated options"
              />
              <button
                type="button"
                disabled={dispatching || !selectedDeviceId || !promptText.trim()}
                onClick={() => void onSendPrompt()}
                className="btn-primary text-xs px-3 py-1.5 disabled:opacity-40"
              >
                Send Prompt
              </button>
            </div>
          </div>
        </section>
      </details>
    </div>
  );
}
