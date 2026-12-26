'use client';

import { useEffect, useState } from 'react';
import { JournalApi } from '@/modules/journal/lib/api';
import type { JournalSettings as JournalSettingsData } from '@/modules/journal/lib/types';
import { LAPTOP_VAULT_CAP_BYTES, type JournalVault } from '@/modules/journal/lib/vault';
import {
  EXACT_ALARM_EXPLAINER_TEXT,
  MISSED_DAY_NUDGE_TEXT,
  WEB_REMINDER_NOTICE,
  requestBatteryExemption,
  requestExactAlarmExemption,
  scheduleDailyReminder,
} from '@/modules/journal/lib/reminders';
import {
  readLiveHelperEnabled,
  selectJournalVault,
  writeLiveHelperEnabled,
} from '@/modules/journal/lib/vault-facade';
import { formatBytes, getStorageQuota } from '@/lib/storage/persistence';
import { StorageStatus } from '@/components/storage/StorageStatus';

/**
 * Journal settings surface (list page). Two consents stay visibly
 * distinct (spec §8.1): live listening while recording is a local opt-in
 * toggle, default off; the nightly summary is a read-only explainer —
 * turning live listening off never stops summaries.
 */
export interface JournalSettingsPanelProps {
  api?: JournalApi;
  vault?: JournalVault;
  /** Vault cap shown in the usage line; defaults to the laptop cap. */
  vaultCapBytes?: number;
  /** Seam: arm the on-device alarm after a save (default: native bridge). */
  onScheduleReminder?: (timeHHMM: string, timezone: string) => Promise<void>;
  /** Seam: open the exact-alarm settings page (default: movement bridge). */
  onRequestExactAlarm?: () => Promise<void>;
  /** Seam: open the battery-optimisation list (default: movement bridge). */
  onRequestBatteryExemption?: () => Promise<void>;
}

function defaultTimezone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  } catch {
    return 'UTC';
  }
}

export function JournalSettingsPanel(props: JournalSettingsPanelProps) {
  const [api] = useState(() => props.api ?? new JournalApi());
  const [vault] = useState(() => props.vault ?? selectJournalVault());
  const vaultCapBytes = props.vaultCapBytes ?? LAPTOP_VAULT_CAP_BYTES;

  const [reminderTime, setReminderTime] = useState('21:30');
  const [timezone, setTimezone] = useState(defaultTimezone);
  const [settingsStatus, setSettingsStatus] = useState<string | null>(null);
  const [settingsError, setSettingsError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [exemptionStatus, setExemptionStatus] = useState<string | null>(null);
  const [exemptionError, setExemptionError] = useState<string | null>(null);

  const [liveListening, setLiveListening] = useState<boolean>(() =>
    readLiveHelperEnabled(),
  );

  const [vaultBytes, setVaultBytes] = useState<number | null>(null);
  const [originQuota, setOriginQuota] = useState<string | null>(null);
  const [rotatedToken, setRotatedToken] = useState<string | null>(null);
  const [rotateError, setRotateError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const settings: JournalSettingsData = await api.getSettings();
        if (!cancelled) {
          setReminderTime(settings.reminderTime);
          setTimezone(settings.timezone);
        }
      } catch {
        // Keep the defaults; the save path surfaces real errors.
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [api]);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const [bytes, quota] = await Promise.all([
          vault.totalBytes(),
          getStorageQuota(),
        ]);
        if (!cancelled) {
          setVaultBytes(bytes);
          setOriginQuota(
            `${quota.formattedUsage} of ${quota.formattedQuota} origin storage used`,
          );
        }
      } catch {
        // Usage display is advisory.
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [vault]);

  const handleSaveReminder = async () => {
    setSaving(true);
    setSettingsError(null);
    setSettingsStatus(null);
    try {
      const saved = await api.updateSettings({ reminderTime, timezone });
      setReminderTime(saved.reminderTime);
      setTimezone(saved.timezone);
      setSettingsStatus('Reminder settings saved.');
      // Best-effort: arm the on-device alarm on this phone. The save
      // already landed server-side (Telegram + calendar follow it), so
      // an unavailable native bridge must never fail or block the save.
      void (props.onScheduleReminder ?? scheduleDailyReminder)(
        saved.reminderTime,
        saved.timezone,
      ).catch(() => {
        // Web/PWA and desktop fall back inside scheduleDailyReminder;
        // anything left is advisory only.
      });
    } catch (err) {
      setSettingsError(
        err instanceof Error ? err.message : 'Could not save reminder settings.',
      );
    } finally {
      setSaving(false);
    }
  };

  const handleExactAlarm = async () => {
    setExemptionError(null);
    setExemptionStatus(null);
    try {
      await (props.onRequestExactAlarm ?? requestExactAlarmExemption)();
      setExemptionStatus(
        'Opened Android settings — allow exact alarms (“Alarms & reminders”) for Potaeto, then come back.',
      );
    } catch {
      setExemptionError(
        'Could not open Android settings from here. Open Settings → Apps → Potaeto → Alarms & reminders and allow exact alarms manually.',
      );
    }
  };

  const handleBatteryExemption = async () => {
    setExemptionError(null);
    setExemptionStatus(null);
    try {
      await (props.onRequestBatteryExemption ?? requestBatteryExemption)();
      setExemptionStatus(
        'Opened the battery settings — set Potaeto to Unrestricted (don’t optimise battery), then come back.',
      );
    } catch {
      setExemptionError(
        'Could not open the battery settings from here. Open Settings → Apps → Potaeto → Battery and choose Unrestricted manually.',
      );
    }
  };

  const handleToggleLive = (next: boolean) => {
    setLiveListening(next);
    writeLiveHelperEnabled(next);
  };

  const handleRotate = async () => {
    setRotateError(null);
    try {
      const token = await api.rotateReminderToken();
      setRotatedToken(token);
    } catch (err) {
      setRotateError(
        err instanceof Error ? err.message : 'Could not rotate the calendar token.',
      );
    }
  };

  const vaultPercent =
    vaultBytes !== null && vaultCapBytes > 0
      ? Math.min(100, Math.round((vaultBytes / vaultCapBytes) * 1000) / 10)
      : 0;

  let timeZoneOptions: string[] = [];
  try {
    timeZoneOptions =
      typeof Intl.supportedValuesOf === 'function'
        ? Intl.supportedValuesOf('timeZone')
        : [];
  } catch {
    timeZoneOptions = [];
  }

  return (
    <section aria-label="Journal settings" className="space-y-5">
      <div className="rounded-xl border border-[var(--card-border)] bg-[var(--card)] px-4 py-4">
        <h3 className="text-sm font-semibold text-[var(--foreground)]">Daily reminder</h3>
        <div className="mt-3 flex flex-wrap items-end gap-3">
          <label className="text-sm text-[var(--muted)]">
            Reminder time
            <input
              type="time"
              aria-label="Reminder time"
              value={reminderTime}
              onChange={(event) => setReminderTime(event.target.value)}
              className="mt-1 block rounded-lg border border-[var(--card-border)] bg-transparent px-2.5 py-1.5 text-[var(--foreground)]"
            />
          </label>
          <label className="text-sm text-[var(--muted)]">
            Timezone
            <input
              type="text"
              aria-label="Timezone"
              value={timezone}
              onChange={(event) => setTimezone(event.target.value)}
              list="journal-timezones"
              className="mt-1 block w-48 rounded-lg border border-[var(--card-border)] bg-transparent px-2.5 py-1.5 text-[var(--foreground)]"
            />
          </label>
          <datalist id="journal-timezones">
            {timeZoneOptions.map((zone) => (
              <option key={zone} value={zone} />
            ))}
          </datalist>
          <button
            type="button"
            onClick={() => void handleSaveReminder()}
            disabled={saving}
            className="btn-secondary px-4 py-1.5 text-sm"
          >
            {saving ? 'Saving…' : 'Save reminder'}
          </button>
        </div>
        {settingsStatus ? (
          <p role="status" className="mt-2 text-sm text-[var(--muted)]">
            {settingsStatus}
          </p>
        ) : null}
        {settingsError ? (
          <p role="alert" className="mt-2 text-sm text-red-600 dark:text-red-300">
            {settingsError}
          </p>
        ) : null}
        <p className="mt-3 text-sm text-[var(--muted)]">
          Daily pings come from Telegram (on your phone the link opens the app’s record
          screen; on your laptop it opens this page), the calendar feed below, and an
          on-device alarm that works even when the server is down. Saving here arms the
          on-device alarm on this phone.
        </p>
        <p className="mt-2 text-sm text-[var(--muted)]">{MISSED_DAY_NUDGE_TEXT}</p>
        <p className="mt-2 text-sm text-[var(--muted)]">{WEB_REMINDER_NOTICE}</p>
        <div className="mt-3 border-t border-[var(--card-border)] pt-3">
          <p className="text-sm text-[var(--muted)]">{EXACT_ALARM_EXPLAINER_TEXT}</p>
          <div className="mt-2 flex flex-wrap gap-2">
            <button
              type="button"
              onClick={() => void handleExactAlarm()}
              className="btn-secondary px-4 py-1.5 text-sm"
            >
              Allow exact alarms
            </button>
            <button
              type="button"
              onClick={() => void handleBatteryExemption()}
              className="btn-secondary px-4 py-1.5 text-sm"
            >
              Battery exemption
            </button>
          </div>
          {exemptionStatus ? (
            <p role="status" className="mt-2 text-sm text-[var(--muted)]">
              {exemptionStatus}
            </p>
          ) : null}
          {exemptionError ? (
            <p role="alert" className="mt-2 text-sm text-red-600 dark:text-red-300">
              {exemptionError}
            </p>
          ) : null}
        </div>
      </div>

      <div className="rounded-xl border border-[var(--card-border)] bg-[var(--card)] px-4 py-4">
        <div className="flex items-center justify-between gap-3">
          <span id="journal-live-label" className="text-sm font-semibold text-[var(--foreground)]">
            Live listening while recording
          </span>
          <button
            type="button"
            role="switch"
            aria-checked={liveListening}
            aria-labelledby="journal-live-label"
            onClick={() => handleToggleLive(!liveListening)}
            className={`relative h-6 w-11 shrink-0 rounded-full transition-colors ${
              liveListening ? 'bg-potato-500' : 'bg-slate-300 dark:bg-slate-600'
            }`}
          >
            <span
              aria-hidden
              className={`absolute top-0.5 h-5 w-5 rounded-full bg-white shadow transition-all ${
                liveListening ? 'left-[1.375rem]' : 'left-0.5'
              }`}
            />
          </button>
        </div>
        <p className="mt-2 text-sm text-[var(--muted)]">
          Off by default. When on, snippets of your transcript go to your configured LLM provider
          during recording so Potaeto can occasionally ask a short question; audio stays on your
          server. Off means recording only — no live listening, no live requests.
        </p>

        <div className="mt-4 border-t border-[var(--card-border)] pt-4">
          <div className="flex items-center justify-between gap-3">
            <span className="text-sm font-semibold text-[var(--foreground)]">Nightly summary</span>
            <span
              role="switch"
              aria-checked={true}
              aria-disabled={true}
              aria-label="Nightly summary"
              className="relative h-6 w-11 shrink-0 rounded-full bg-potato-500/60"
            >
              <span
                aria-hidden
                className="absolute left-[1.375rem] top-0.5 h-5 w-5 rounded-full bg-white shadow"
              />
            </span>
          </div>
          <p className="mt-2 text-sm text-[var(--muted)]">
            Read-only: each entry is summarised after transcription using your configured provider.
            Turning live listening off does not stop summaries — live listening is only about
            questions during recording, and nightly summary processing always uses your configured
            provider.
          </p>
        </div>
      </div>

      <div className="rounded-xl border border-[var(--card-border)] bg-[var(--card)] px-4 py-4">
        <h3 className="text-sm font-semibold text-[var(--foreground)]">Vault on this device</h3>
        <p className="mt-2 text-sm text-[var(--muted)]">
          {vaultBytes === null
            ? 'Checking vault usage…'
            : `${formatBytes(vaultBytes)} of ${formatBytes(vaultCapBytes)} (${vaultPercent}%) held on this device.`}
        </p>
        {originQuota ? (
          <p className="mt-1 text-xs text-[var(--muted)]">{originQuota}</p>
        ) : null}
        <div className="mt-3">
          <StorageStatus />
        </div>
      </div>

      <div className="rounded-xl border border-[var(--card-border)] bg-[var(--card)] px-4 py-4">
        <h3 className="text-sm font-semibold text-[var(--foreground)]">Calendar feed</h3>
        <p className="mt-2 text-sm text-[var(--muted)]">
          Rotating replaces the subscribable calendar token immediately; update your calendar
          subscription with the new URL afterwards.
        </p>
        <button
          type="button"
          onClick={() => void handleRotate()}
          className="btn-secondary mt-3 px-4 py-1.5 text-sm"
        >
          Rotate calendar token
        </button>
        {rotateError ? (
          <p role="alert" className="mt-2 text-sm text-red-600 dark:text-red-300">
            {rotateError}
          </p>
        ) : null}
        {rotatedToken ? (
          <div className="mt-3 space-y-2">
            <p className="text-sm text-[var(--foreground)]">
              Shown once — copy it into your calendar subscription now:
            </p>
            <code className="block break-all rounded-lg bg-[var(--card-border)]/40 px-3 py-2 text-xs">
              {rotatedToken}
            </code>
            <code className="block break-all rounded-lg bg-[var(--card-border)]/40 px-3 py-2 text-xs">
              {typeof api.reminderIcsUrl === 'function'
                ? api.reminderIcsUrl(rotatedToken)
                : rotatedToken}
            </code>
          </div>
        ) : null}
      </div>
    </section>
  );
}
