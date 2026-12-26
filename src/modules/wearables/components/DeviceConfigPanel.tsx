'use client';

import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import type { WearablesApi } from '@/modules/wearables/lib/api';
import { agoSuffix } from '@/modules/wearables/lib/format';
import type {
  WearableConfigHistoryEntry,
  WearableConfigKeySpec,
  WearableDeviceConfig,
  WearableDeviceConfigStatus,
} from '@/modules/wearables/lib/types';

export interface DeviceConfigPanelProps {
  api: WearablesApi;
  selectedDeviceId: string;
  overviewStatus?: WearableDeviceConfigStatus;
  onSaved?: () => void;
}

type FieldKind = 'enum' | 'int' | 'bool';

interface FieldDef {
  key: string;
  label: string;
  kind: FieldKind;
}

interface SectionDef {
  title: string;
  fields: FieldDef[];
}

const SECTIONS: SectionDef[] = [
  {
    title: 'Capture',
    fields: [{ key: 'profile', label: 'Capture profile', kind: 'enum' }],
  },
  {
    title: 'PPG & HR',
    fields: [
      { key: 'ppg_burst_interval_min', label: 'PPG burst interval (min)', kind: 'int' },
      { key: 'ppg_burst_duration_sec', label: 'PPG burst duration (sec)', kind: 'int' },
      { key: 'ppg_burst_enabled', label: 'PPG bursts enabled', kind: 'bool' },
      { key: 'ppg_burst_include_hr', label: 'Include HR in PPG bursts', kind: 'bool' },
      { key: 'heart_rate_enabled', label: 'Heart rate enabled', kind: 'bool' },
    ],
  },
  {
    title: 'Solo HR',
    fields: [
      { key: 'solo_hr_burst_enabled', label: 'Solo HR bursts enabled', kind: 'bool' },
      { key: 'solo_hr_burst_interval_min', label: 'Solo HR burst interval (min)', kind: 'int' },
      { key: 'solo_hr_burst_duration_sec', label: 'Solo HR burst duration (sec)', kind: 'int' },
      { key: 'solo_hr_interleave_after_ppg', label: 'Interleave solo HR after PPG', kind: 'bool' },
    ],
  },
  {
    title: 'Ambient Sensors',
    fields: [
      { key: 'light_enabled', label: 'Ambient light enabled', kind: 'bool' },
      { key: 'light_fifo_latency_us', label: 'Light FIFO latency (µs)', kind: 'int' },
      { key: 'pressure_enabled', label: 'Barometric pressure enabled', kind: 'bool' },
      { key: 'pressure_period_us', label: 'Pressure period (µs)', kind: 'int' },
      { key: 'pressure_fifo_latency_us', label: 'Pressure FIFO latency (µs)', kind: 'int' },
    ],
  },
  {
    title: 'Motion-Gated IMU',
    fields: [
      { key: 'motion_gated_imu_enabled', label: 'Motion-gated IMU enabled', kind: 'bool' },
      { key: 'gyro_period_us', label: 'Gyroscope period (µs)', kind: 'int' },
      { key: 'rotation_vector_enabled', label: 'Rotation vector enabled', kind: 'bool' },
      { key: 'magnetometer_enabled', label: 'Magnetometer enabled', kind: 'bool' },
    ],
  },
  {
    title: 'Wrist gating',
    fields: [
      { key: 'wrist_gating_enabled', label: 'Wrist gating enabled', kind: 'bool' },
      { key: 'wrist_off_readings_to_confirm', label: 'Wrist off readings to confirm', kind: 'int' },
      { key: 'wrist_off_confirm_sec', label: 'Wrist off confirm (sec)', kind: 'int' },
      { key: 'wrist_on_readings_to_confirm', label: 'Wrist on readings to confirm', kind: 'int' },
      { key: 'wrist_check_interval_min', label: 'Wrist check interval (min)', kind: 'int' },
    ],
  },
  {
    title: 'Sync & radio',
    fields: [
      { key: 'sync_interval_min', label: 'Sync interval (min)', kind: 'int' },
      { key: 'command_poll_interval_min', label: 'Command poll interval (min)', kind: 'int' },
      { key: 'eco_store_and_forward', label: 'Eco store and forward', kind: 'bool' },
      { key: 'active_poll_enabled', label: 'Active poll enabled', kind: 'bool' },
      {
        key: 'sync_wifi_prompt_mode',
        label: '5s Keep Wi-Fi On prompt after button sync',
        kind: 'bool',
      },
    ],
  },
  {
    title: 'Battery',
    fields: [
      { key: 'battery_saver_enabled', label: 'Battery saver enabled', kind: 'bool' },
      { key: 'battery_low_pct', label: 'Battery low threshold (%)', kind: 'int' },
      { key: 'battery_critical_pct', label: 'Battery critical threshold (%)', kind: 'int' },
    ],
  },
  {
    title: 'Analysis flags',
    fields: [
      { key: 'analysis_hr_enabled', label: 'HR analysis', kind: 'bool' },
      { key: 'analysis_hrv_enabled', label: 'HRV analysis', kind: 'bool' },
      { key: 'analysis_activity_enabled', label: 'Activity analysis', kind: 'bool' },
      { key: 'analysis_steps_enabled', label: 'Steps analysis', kind: 'bool' },
      { key: 'analysis_sleep_enabled', label: 'Sleep analysis', kind: 'bool' },
      { key: 'analysis_respiration_enabled', label: 'Respiration analysis', kind: 'bool' },
      { key: 'analysis_energy_enabled', label: 'Energy analysis', kind: 'bool' },
    ],
  },
];

function intSpec(
  def: number,
  minimum: number,
  maximum: number,
  opts: Partial<WearableConfigKeySpec> = {},
): WearableConfigKeySpec {
  return {
    type: 'int',
    default: def,
    scope: 'capture',
    min_version_code: 4,
    minimum,
    maximum,
    choices: null,
    radio_interval: false,
    ...opts,
  };
}

function boolSpec(def: boolean, opts: Partial<WearableConfigKeySpec> = {}): WearableConfigKeySpec {
  return {
    type: 'bool',
    default: def,
    scope: 'capture',
    ...opts,
    min_version_code: 4,
    minimum: null,
    maximum: null,
    choices: null,
    radio_interval: false,
  };
}

// Fallback bounds mirror the server spec table; server-provided spec entries
// (from the device-config envelope or /config/spec) override these per key.
const FALLBACK_SPEC: Record<string, WearableConfigKeySpec> = {
  profile: {
    type: 'enum',
    default: 'eco_continuous',
    scope: 'capture',
    min_version_code: 1,
    minimum: null,
    maximum: null,
    choices: ['eco_continuous', 'gps_imu', 'imu_50hz', 'imu_hr', 'multimodal_exp', 'ppg_exp_65572'],
    radio_interval: false,
  },
  sync_interval_min: intSpec(0, 0, 180, { min_version_code: 1, radio_interval: true }),
  command_poll_interval_min: intSpec(0, 0, 180, { radio_interval: true }),
  ppg_burst_interval_min: intSpec(15, 0, 120, { min_version_code: 1 }),
  ppg_burst_duration_sec: intSpec(20, 5, 60),
  ppg_burst_include_hr: boolSpec(false),
  ppg_burst_enabled: boolSpec(true),
  heart_rate_enabled: boolSpec(true),
  solo_hr_burst_enabled: boolSpec(true),
  solo_hr_burst_interval_min: intSpec(5, 0, 120),
  solo_hr_burst_duration_sec: intSpec(30, 15, 60),
  solo_hr_interleave_after_ppg: boolSpec(true),
  light_enabled: boolSpec(true),
  light_fifo_latency_us: intSpec(60_000_000, 0, 600_000_000),
  pressure_enabled: boolSpec(true),
  pressure_period_us: intSpec(1_000_000, 100_000, 10_000_000),
  pressure_fifo_latency_us: intSpec(60_000_000, 0, 600_000_000),
  motion_gated_imu_enabled: boolSpec(false),
  gyro_period_us: intSpec(40_000, 10_000, 1_000_000),
  rotation_vector_enabled: boolSpec(false),
  magnetometer_enabled: boolSpec(false),
  sync_wifi_prompt_mode: boolSpec(false),
  wrist_gating_enabled: boolSpec(true),
  wrist_off_readings_to_confirm: intSpec(2, 1, 10),
  wrist_off_confirm_sec: intSpec(60, 0, 3600),
  wrist_on_readings_to_confirm: intSpec(3, 1, 10),
  wrist_check_interval_min: intSpec(10, 1, 180),
  eco_store_and_forward: boolSpec(true),
  active_poll_enabled: boolSpec(false),
  battery_saver_enabled: boolSpec(true),
  battery_low_pct: intSpec(15, 1, 100),
  battery_critical_pct: intSpec(8, 0, 100),
  analysis_hr_enabled: boolSpec(true, { scope: 'server' }),
  analysis_hrv_enabled: boolSpec(true, { scope: 'server' }),
  analysis_activity_enabled: boolSpec(true, { scope: 'server' }),
  analysis_steps_enabled: boolSpec(true, { scope: 'server' }),
  analysis_sleep_enabled: boolSpec(false, { scope: 'server' }),
  analysis_respiration_enabled: boolSpec(false, { scope: 'server' }),
  analysis_energy_enabled: boolSpec(false, { scope: 'server' }),
};

const ECO_30_PRESET: Record<string, unknown> = {
  sync_interval_min: 30,
  ppg_burst_interval_min: 15,
  eco_store_and_forward: true,
};
const ECO_60_PRESET: Record<string, unknown> = {
  sync_interval_min: 60,
  ppg_burst_interval_min: 30,
  eco_store_and_forward: true,
};
const MANUAL_SYNC_PRESET: Record<string, unknown> = { sync_interval_min: 0 };

function errorMessage(err: unknown, fallback: string): string {
  return err instanceof Error ? err.message : fallback;
}

function errorStatus(err: unknown): number | undefined {
  if (err && typeof err === 'object' && 'status' in err) {
    const status = (err as { status?: unknown }).status;
    return typeof status === 'number' ? status : undefined;
  }
  return undefined;
}

function isConflictError(err: unknown, message: string): boolean {
  return errorStatus(err) === 409 || /409|conflict|stale/i.test(message);
}

function mergeSpec(
  serverSpec?: Record<string, WearableConfigKeySpec>,
): Record<string, WearableConfigKeySpec> {
  const merged: Record<string, WearableConfigKeySpec> = { ...FALLBACK_SPEC };
  if (serverSpec) {
    for (const [key, entry] of Object.entries(serverSpec)) {
      merged[key] = { ...merged[key], ...entry };
    }
  }
  return merged;
}

function buildBaseConfig(
  config: WearableDeviceConfig,
  mergedSpec: Record<string, WearableConfigKeySpec>,
): Record<string, unknown> {
  const base: Record<string, unknown> = {};
  for (const [key, entry] of Object.entries(mergedSpec)) {
    if (entry.default !== undefined) base[key] = entry.default;
  }
  return { ...base, ...(config.config ?? {}), ...(config.desired_config ?? {}) };
}

function computeOverrides(
  draft: Record<string, unknown>,
  base: Record<string, unknown>,
): Record<string, unknown> {
  const overrides: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(draft)) {
    if (!Object.is(value, base[key])) overrides[key] = value;
  }
  return overrides;
}

function legacyNoteFrom(config: WearableDeviceConfig | null): string | null {
  if (!config?.legacy_wake_hint_enqueued && !config?.legacy_command_id) return null;
  const idPart = config.legacy_command_id ? ` (${config.legacy_command_id})` : '';
  return `Legacy wake hint enqueued${idPart}: older watch builds receive the sync/PPG subset via set_config.`;
}

function asNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function RelativeTimestamp({
  value,
  nowMs,
}: {
  value?: string | null;
  nowMs: number;
}) {
  if (!value) return <>—</>;
  const parsed = Date.parse(value);
  if (!Number.isFinite(parsed)) return <>—</>;
  return (
    <time dateTime={value} title={value}>
      {agoSuffix(parsed, nowMs)}
    </time>
  );
}

export function DeviceConfigPanel({
  api,
  selectedDeviceId,
  overviewStatus,
  onSaved,
}: DeviceConfigPanelProps) {
  const [deviceConfig, setDeviceConfig] = useState<WearableDeviceConfig | null>(null);
  const [spec, setSpec] = useState<Record<string, WearableConfigKeySpec>>(FALLBACK_SPEC);
  const [draft, setDraft] = useState<Record<string, unknown>>({});
  const [baseConfig, setBaseConfig] = useState<Record<string, unknown>>({});
  const [history, setHistory] = useState<WearableConfigHistoryEntry[]>([]);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [isConflict, setIsConflict] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [legacyNote, setLegacyNote] = useState<string | null>(null);
  const [nowMs] = useState(() => Date.now());
  const [openSections, setOpenSections] = useState<Record<string, boolean>>(() => {
    const initial: Record<string, boolean> = {};
    for (const section of SECTIONS) {
      initial[section.title] = section.title === 'Capture' || section.title === 'Sync & radio';
    }
    return initial;
  });

  const loadSeqRef = useRef(0);
  const onSavedRef = useRef(onSaved);
  onSavedRef.current = onSaved;

  const applyLoadedConfig = useCallback(
    (config: WearableDeviceConfig, serverSpec?: Record<string, WearableConfigKeySpec>) => {
      const mergedSpec = mergeSpec(serverSpec ?? config.spec);
      const base = buildBaseConfig(config, mergedSpec);
      setSpec(mergedSpec);
      setDeviceConfig(config);
      setBaseConfig(base);
      setDraft({ ...base });
    },
    [],
  );

  const loadConfigHistory = useCallback(
    async (deviceId: string, seq: number) => {
      if (typeof api.getConfigHistory !== 'function') return;
      try {
        const result = await api.getConfigHistory(deviceId, 5);
        if (seq !== loadSeqRef.current) return;
        setHistory(result.history ?? []);
      } catch {
        if (seq === loadSeqRef.current) setHistory([]);
      }
    },
    [api],
  );

  const loadConfig = useCallback(
    async (deviceId: string): Promise<WearableDeviceConfig | null> => {
      const seq = ++loadSeqRef.current;
      setLoading(true);
      setLoadError(null);
      try {
        const config = await api.getDeviceConfig(deviceId);
        if (seq !== loadSeqRef.current) return null;
        let serverSpec = config.spec;
        if (!serverSpec && typeof api.getConfigSpec === 'function') {
          try {
            const specResponse = await api.getConfigSpec();
            if (seq !== loadSeqRef.current) return null;
            serverSpec = specResponse.spec;
          } catch {
            // Fall back to the built-in bounds mirror.
          }
        }
        if (seq !== loadSeqRef.current) return null;
        applyLoadedConfig(config, serverSpec);
        void loadConfigHistory(deviceId, seq);
        return config;
      } catch (err) {
        if (seq !== loadSeqRef.current) return null;
        setLoadError(errorMessage(err, 'Failed to load device config'));
        setDeviceConfig(null);
        return null;
      } finally {
        if (seq === loadSeqRef.current) setLoading(false);
      }
    },
    [api, applyLoadedConfig, loadConfigHistory],
  );

  useEffect(() => {
    if (!selectedDeviceId) {
      loadSeqRef.current += 1;
      setDeviceConfig(null);
      setDraft({});
      setBaseConfig({});
      setHistory([]);
      setLoadError(null);
      setSaveError(null);
      setIsConflict(false);
      setNotice(null);
      setLegacyNote(null);
      setLoading(false);
      return;
    }
    setSaveError(null);
    setIsConflict(false);
    setNotice(null);
    setLegacyNote(null);
    void loadConfig(selectedDeviceId);
  }, [selectedDeviceId, loadConfig]);

  // Keep the sequence guard honest on unmount.
  useEffect(() => {
    return () => {
      loadSeqRef.current += 1;
    };
  }, []);

  const dirtyOverrides = useMemo(
    () => computeOverrides(draft, baseConfig),
    [draft, baseConfig],
  );
  const dirtyKeys = Object.keys(dirtyOverrides);

  const saveOverrides = useCallback(
    async (
      overrides: Record<string, unknown>,
      baseRevision: number | undefined,
    ): Promise<boolean> => {
      if (!selectedDeviceId) return false;
      setSaving(true);
      setSaveError(null);
      setIsConflict(false);
      setNotice(null);
      try {
        const result = await api.putDeviceConfig(selectedDeviceId, overrides, {
          ...(baseRevision !== undefined ? { base_revision: baseRevision } : {}),
        });
        setLegacyNote(legacyNoteFrom(result));
        setNotice('Saved. Awaiting watch acknowledgement.');
        await loadConfig(selectedDeviceId);
        onSavedRef.current?.();
        return true;
      } catch (err) {
        const message = errorMessage(err, 'Failed to save device config');
        setSaveError(message);
        setIsConflict(isConflictError(err, message));
        return false;
      } finally {
        setSaving(false);
      }
    },
    [api, selectedDeviceId, loadConfig],
  );

  async function handleSave() {
    if (dirtyKeys.length === 0) return;
    await saveOverrides(dirtyOverrides, deviceConfig?.desired_revision);
  }

  function handleDiscard() {
    if (!deviceConfig) return;
    setDraft({ ...baseConfig });
    setSaveError(null);
    setIsConflict(false);
  }

  async function handleRetrySave() {
    if (!selectedDeviceId) return;
    setSaving(true);
    try {
      const fresh = await api.getDeviceConfig(selectedDeviceId);
      const mergedSpec = mergeSpec(fresh.spec ?? spec);
      const freshBase = buildBaseConfig(fresh, mergedSpec);
      const overrides = computeOverrides(draft, freshBase);
      if (Object.keys(overrides).length === 0) {
        applyLoadedConfig(fresh, fresh.spec);
        setSaveError(null);
        setIsConflict(false);
        return;
      }
      await saveOverrides(overrides, fresh.desired_revision);
    } catch (err) {
      const message = errorMessage(err, 'Failed to save device config');
      setSaveError(message);
      setIsConflict(isConflictError(err, message));
    } finally {
      setSaving(false);
    }
  }

  async function handleRollback(revision: number) {
    if (!selectedDeviceId || typeof api.rollbackConfig !== 'function') return;
    setSaving(true);
    setSaveError(null);
    setIsConflict(false);
    setNotice(null);
    try {
      const result = await api.rollbackConfig(selectedDeviceId, revision);
      setLegacyNote(legacyNoteFrom(result));
      setNotice(`Rolled back to v${revision}. Awaiting watch acknowledgement.`);
      await loadConfig(selectedDeviceId);
      onSavedRef.current?.();
    } catch (err) {
      const message = errorMessage(err, 'Rollback failed');
      setSaveError(message);
      setIsConflict(isConflictError(err, message));
    } finally {
      setSaving(false);
    }
  }

  function setField(key: string, value: unknown) {
    setDraft((current) => ({ ...current, [key]: value }));
  }

  const unsupportedKeys = useMemo(
    () => deviceConfig?.unsupported_keys ?? [],
    [deviceConfig?.unsupported_keys],
  );
  const unsupportedSet = useMemo(() => new Set(unsupportedKeys), [unsupportedKeys]);

  const desiredRevision = deviceConfig?.desired_revision ?? overviewStatus?.desired_revision;
  const appliedRevision = overviewStatus?.applied_revision ?? deviceConfig?.applied_revision;
  const ackStatus = overviewStatus?.ack_status ?? deviceConfig?.ack_status;
  const confirmed =
    desiredRevision != null &&
    appliedRevision != null &&
    appliedRevision >= desiredRevision &&
    ackStatus === 'applied';
  const legacyDisplay = legacyNote ?? legacyNoteFrom(deviceConfig);

  const syncValue = asNumber(draft.sync_interval_min);
  const pollValue = asNumber(draft.command_poll_interval_min);
  const cadenceCandidates = [syncValue, pollValue].filter(
    (v): v is number => v !== null && v > 0,
  );
  const effectiveCadence = cadenceCandidates.length > 0 ? Math.min(...cadenceCandidates) : 0;
  const showPollWarning =
    syncValue !== null && pollValue !== null && pollValue > 0 && syncValue > 0 && pollValue < syncValue;

  function hintFor(key: string): string {
    if (unsupportedSet.has(key)) return 'Unavailable on this watch build.';
    const entry = spec[key] ?? FALLBACK_SPEC[key];
    if (!entry) return '';
    if (entry.type === 'enum') return '';
    if (entry.radio_interval) {
      return `0 = Manual · 15–${entry.maximum ?? 180} min`;
    }
    if (entry.minimum != null && entry.maximum != null) {
      return `${entry.minimum}–${entry.maximum}`;
    }
    if (entry.choices && entry.choices.length > 0) {
      return entry.choices.join(', ');
    }
    return '';
  }

  return (
    <div className="card p-5 space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="font-semibold text-base text-[var(--foreground)]">Device Config</h2>
        <div className="flex flex-wrap gap-1.5">
          <button
            type="button"
            disabled={saving || !deviceConfig}
            onClick={() =>
              void saveOverrides({ ...ECO_30_PRESET }, deviceConfig?.desired_revision)
            }
            className="btn-secondary text-xs px-2.5 py-1.5 disabled:opacity-40"
          >
            Eco 30m Sync
          </button>
          <button
            type="button"
            disabled={saving || !deviceConfig}
            onClick={() =>
              void saveOverrides({ ...ECO_60_PRESET }, deviceConfig?.desired_revision)
            }
            className="btn-secondary text-xs px-2.5 py-1.5 disabled:opacity-40"
          >
            Eco 60m Sync
          </button>
          <button
            type="button"
            disabled={saving || !deviceConfig}
            onClick={() =>
              void saveOverrides({ ...MANUAL_SYNC_PRESET }, deviceConfig?.desired_revision)
            }
            className="btn-secondary text-xs px-2.5 py-1.5 disabled:opacity-40"
          >
            Manual sync
          </button>
        </div>
      </div>

      {!selectedDeviceId ? (
        <p className="text-xs text-[var(--muted)]">
          Select a wearable device to view its config.
        </p>
      ) : loading && !deviceConfig ? (
        <p className="text-xs text-[var(--muted)]" role="status">
          Loading device config…
        </p>
      ) : loadError ? (
        <div role="alert" className="text-xs text-red-500 space-y-2">
          <p>Failed to load device config: {loadError}</p>
          <button
            type="button"
            onClick={() => void loadConfig(selectedDeviceId)}
            className="btn-secondary text-xs px-3 py-1.5"
          >
            Retry load
          </button>
        </div>
      ) : (
        <>
          <div className="text-xs space-y-1">
            <p className="font-medium">
              Desired v{desiredRevision ?? '—'} · Applied v{appliedRevision ?? '—'} ·{' '}
              {ackStatus ?? '—'}
              {confirmed ? ' · Confirmed applied' : ' · Pending watch acknowledgement'}
            </p>
            <p className="text-[var(--muted)]">
              Desired updated{' '}
              <RelativeTimestamp
                value={deviceConfig?.updated_at ?? overviewStatus?.updated_at}
                nowMs={nowMs}
              />{' '}
              · Last ack{' '}
              <RelativeTimestamp
                value={deviceConfig?.last_ack_at ?? overviewStatus?.last_ack_at}
                nowMs={nowMs}
              />
            </p>
            <p className="text-[var(--muted)]">Changes apply on the watch&apos;s next sync.</p>
          </div>

          {unsupportedKeys.length > 0 && (
            <p className="text-[11px] text-amber-600 dark:text-amber-400">
              Not supported by this watch build: {unsupportedKeys.join(', ')} — those keys cannot
              be applied until the watch app understands them.
            </p>
          )}

          {legacyDisplay && (
            <p className="text-[11px] text-[var(--muted)]">{legacyDisplay}</p>
          )}

          <div className="divide-y divide-[var(--card-border)] overflow-hidden rounded-xl border border-[var(--card-border)] bg-[var(--card)]">
            {SECTIONS.map((section) => {
              const isOpen = openSections[section.title] ?? false;
              const dirtyCount = section.fields.filter((field) =>
                Object.prototype.hasOwnProperty.call(dirtyOverrides, field.key),
              ).length;
              const boolFields = section.fields.filter((field) => field.kind === 'bool');
              const enabledBoolCount = boolFields.filter((field) =>
                Boolean(draft[field.key]),
              ).length;
              let badgeText: string | null = null;
              if (dirtyCount > 0) {
                badgeText = `${dirtyCount} changed`;
              } else if (boolFields.length === section.fields.length) {
                badgeText = `${enabledBoolCount}/${section.fields.length} on`;
              } else if (boolFields.length > 0) {
                badgeText = `${enabledBoolCount}/${boolFields.length} on`;
              } else {
                const enumField = section.fields.find((field) => field.kind === 'enum');
                if (enumField) badgeText = String(draft[enumField.key] ?? '—');
              }
              return (
                <details
                  key={section.title}
                  open={isOpen}
                  onToggle={(e) => {
                    const nextOpen = e.currentTarget.open;
                    setOpenSections((current) =>
                      current[section.title] === nextOpen
                        ? current
                        : { ...current, [section.title]: nextOpen },
                    );
                  }}
                >
                  <summary className="flex min-h-[44px] cursor-pointer list-none items-center justify-between gap-3 px-3 py-2.5 text-xs font-semibold text-[var(--foreground)] hover:bg-[var(--background)] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-potato-500 marker:hidden">
                    <span className="inline-flex min-w-0 items-center gap-2">
                      <span
                        aria-hidden="true"
                        className={`inline-block text-[10px] text-[var(--muted)] transition-transform ${
                          isOpen ? 'rotate-90' : ''
                        }`}
                      >
                        ▸
                      </span>
                      <span className="truncate">{section.title}</span>
                    </span>
                    {badgeText && (
                      <span
                        className={
                          dirtyCount > 0
                            ? 'shrink-0 rounded-full border border-potato-500/40 bg-potato-500/15 px-2 py-0.5 text-[10px] font-semibold text-potato-600 dark:text-potato-400'
                            : 'max-w-[10rem] shrink-0 truncate rounded-full border border-[var(--card-border)] bg-[var(--background)] px-2 py-0.5 text-[10px] font-medium text-[var(--muted)]'
                        }
                      >
                        {badgeText}
                      </span>
                    )}
                  </summary>
                  <fieldset aria-label={section.title} className="space-y-1 px-3 pb-3 pt-1">
                    <legend className="sr-only">{section.title}</legend>
                    {section.fields.map((field) => {
                      const id = `cfg-${field.key}`;
                      const hintId = `cfg-${field.key}-hint`;
                      const disabled = saving || unsupportedSet.has(field.key);
                      const hint = hintFor(field.key);
                      let control: ReactNode;
                      if (field.kind === 'enum') {
                        const choices =
                          spec[field.key]?.choices ?? FALLBACK_SPEC[field.key]?.choices ?? [];
                        control = (
                          <select
                            id={id}
                            aria-describedby={hint ? hintId : undefined}
                            disabled={disabled}
                            value={String(draft[field.key] ?? spec[field.key]?.default ?? '')}
                            onChange={(e) => setField(field.key, e.target.value)}
                            className="min-h-[44px] sm:min-h-[32px] text-xs rounded-lg px-2 py-1 bg-[var(--card)] border border-[var(--card-border)] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-potato-500 disabled:opacity-40"
                          >
                            {choices.map((choice) => (
                              <option key={choice} value={choice}>
                                {choice}
                              </option>
                            ))}
                          </select>
                        );
                      } else if (field.kind === 'bool') {
                        control = (
                          <label
                            htmlFor={id}
                            className={`relative inline-flex min-h-[44px] min-w-[44px] shrink-0 cursor-pointer items-center justify-end ${
                              disabled ? 'cursor-not-allowed opacity-40' : ''
                            }`}
                          >
                            <input
                              id={id}
                              type="checkbox"
                              role="switch"
                              aria-checked={Boolean(draft[field.key])}
                              aria-describedby={hint ? hintId : undefined}
                              disabled={disabled}
                              checked={Boolean(draft[field.key])}
                              onChange={(e) => setField(field.key, e.target.checked)}
                              className="sr-only peer"
                            />
                            <span
                              aria-hidden="true"
                              className="relative h-6 w-11 rounded-full border border-[var(--card-border)] bg-[var(--background)] transition-colors after:absolute after:left-0.5 after:top-0.5 after:h-[18px] after:w-[18px] after:rounded-full after:bg-white after:shadow-sm after:transition-transform after:content-[''] peer-checked:border-potato-500 peer-checked:bg-potato-500 peer-checked:after:translate-x-5 peer-focus-visible:outline peer-focus-visible:outline-2 peer-focus-visible:outline-offset-2 peer-focus-visible:outline-potato-500"
                            />
                          </label>
                        );
                      } else {
                        const fieldSpec = spec[field.key] ?? FALLBACK_SPEC[field.key];
                        control = (
                          <input
                            id={id}
                            type="number"
                            aria-describedby={hint ? hintId : undefined}
                            disabled={disabled}
                            min={fieldSpec?.minimum ?? undefined}
                            max={fieldSpec?.maximum ?? undefined}
                            value={
                              draft[field.key] === '' || draft[field.key] == null
                                ? ''
                                : String(draft[field.key])
                            }
                            onChange={(e) => {
                              const n = e.target.valueAsNumber;
                              setField(field.key, Number.isFinite(n) ? n : 0);
                            }}
                            className="w-28 min-h-[44px] sm:min-h-[32px] text-xs px-2 py-1 rounded-lg bg-[var(--card)] border border-[var(--card-border)] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-potato-500 disabled:opacity-40"
                          />
                        );
                      }
                      return (
                        <div
                          key={field.key}
                          className="flex items-center justify-between gap-3 min-h-[44px]"
                        >
                          <div className="min-w-0">
                            <label
                              htmlFor={id}
                              className="text-xs text-[var(--foreground)] block cursor-pointer py-0.5"
                            >
                              {field.label}
                            </label>
                            {hint && (
                              <p id={hintId} className="text-[11px] text-[var(--muted)]">
                                {hint}
                              </p>
                            )}
                          </div>
                          {control}
                        </div>
                      );
                    })}
                  </fieldset>
                </details>
              );
            })}
          </div>

          <div className="text-xs space-y-1">
            <p>
              Effective radio cadence:{' '}
              {effectiveCadence > 0 ? `every ${effectiveCadence}m` : 'Manual only'}
            </p>
            {showPollWarning && (
              <p className="text-amber-600 dark:text-amber-400">
                Warning: the poll interval ({pollValue}m) is shorter than sync interval (
                {syncValue}m) — the watch wakes for commands more often than it uploads.
              </p>
            )}
          </div>

          {saveError && (
            <div role="alert" className="text-xs text-red-500 space-y-2">
              <p>
                {isConflict
                  ? `Save conflict: ${saveError}`
                  : `Failed to save device config: ${saveError}`}
              </p>
              {isConflict && (
                <button
                  type="button"
                  disabled={saving}
                  onClick={() => void handleRetrySave()}
                  className="btn-secondary text-xs px-3 py-1.5 disabled:opacity-40"
                >
                  Retry save
                </button>
              )}
            </div>
          )}

          {notice && <p className="text-xs text-potato-600 dark:text-potato-400">{notice}</p>}

          <div
            className={
              dirtyKeys.length > 0
                ? 'sticky bottom-[max(0.5rem,env(safe-area-inset-bottom,0px))] z-20 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-potato-500/40 bg-[var(--background)] px-3 py-2.5 shadow-lg'
                : 'flex flex-wrap items-center gap-2 rounded-xl border border-[var(--card-border)] bg-[var(--background)] px-3 py-2.5'
            }
          >
            <div className="flex items-center gap-2">
              <button
                type="button"
                disabled={saving || !deviceConfig || dirtyKeys.length === 0}
                onClick={() => void handleSave()}
                className="btn-primary text-xs px-3.5 py-2 disabled:opacity-40"
              >
                Save device config
              </button>
              {dirtyKeys.length > 0 && (
                <button
                  type="button"
                  disabled={saving}
                  onClick={handleDiscard}
                  className="btn-secondary text-xs px-3 py-2 disabled:opacity-40"
                >
                  Discard
                </button>
              )}
            </div>
            {dirtyKeys.length > 0 && (
              <span className="text-[11px] text-[var(--muted)]">
                {dirtyKeys.length} unsaved change{dirtyKeys.length === 1 ? '' : 's'} · applies next
                sync
              </span>
            )}
          </div>

          {history.length > 0 && (
            <div className="space-y-1.5">
              <h3 className="text-xs font-semibold text-[var(--foreground)]">Config history</h3>
              <ul className="space-y-1 text-xs">
                {history.map((entry) => (
                  <li key={entry.id} className="flex items-center justify-between gap-2">
                    <span className="text-[var(--muted)]">
                      v{entry.revision} ·{' '}
                      {Number.isFinite(Date.parse(entry.created_at)) ? (
                        <time dateTime={entry.created_at} title={entry.created_at}>
                          {agoSuffix(Date.parse(entry.created_at), nowMs)}
                        </time>
                      ) : (
                        entry.created_at
                      )}
                      {entry.changed_keys.length > 0
                        ? ` · ${entry.changed_keys.join(', ')}`
                        : ''}
                    </span>
                    {entry.revision !== deviceConfig?.desired_revision &&
                      typeof api.rollbackConfig === 'function' && (
                        <button
                          type="button"
                          disabled={saving}
                          onClick={() => void handleRollback(entry.revision)}
                          className="btn-ghost text-xs px-2 py-1 disabled:opacity-40"
                        >
                          Rollback to v{entry.revision}
                        </button>
                      )}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </>
      )}
    </div>
  );
}
