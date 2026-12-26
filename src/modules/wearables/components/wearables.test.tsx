import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { readFileSync } from 'node:fs';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { WearablesApi } from '@/modules/wearables/lib/api';
import type {
  WearableCommand,
  WearableConfigKeySpec,
  WearableDailyRollup,
  WearableDeviceConfig,
  WearableSessionAnalysis,
  WearablesOverview,
} from '@/modules/wearables/lib/types';
import { WearablesChart } from './WearablesChart';
import { WearablesShell } from './WearablesShell';

// No CoreProvider mock: the shell resolves its server URL via the
// lightweight useServerBaseUrl hook, so rendering here (no provider
// mounted) proves the route no longer boots the Dexie/SyncEngine stack.
//
// next/dynamic stub: renders the `loading` placeholder first, then swaps
// in the lazily imported component after a short delay so tests can
// observe the reserved-height fallback before the chart mounts.
vi.mock('next/dynamic', async () => {
  const React = await import('react');
  return {
    default: (
      loader: () => Promise<unknown>,
      opts?: { loading?: () => React.ReactNode },
    ) => {
      return function MockDynamic(props: Record<string, unknown>) {
        const [Comp, setComp] = React.useState<React.ComponentType<
          Record<string, unknown>
        > | null>(null);
        React.useEffect(() => {
          let alive = true;
          const timer = setTimeout(() => {
            void loader().then((comp) => {
              if (alive) {
                setComp(() => comp as React.ComponentType<Record<string, unknown>>);
              }
            });
          }, 250);
          return () => {
            alive = false;
            clearTimeout(timer);
          };
        }, []);
        if (!Comp) return opts?.loading ? opts.loading() : null;
        return React.createElement(Comp, props);
      };
    },
  };
});

vi.mock('uplot', () => ({
  default: class MockUPlot {
    setSize = vi.fn();
    destroy = vi.fn();
  },
}));

const overviewFixture: WearablesOverview = {
  devices: [
    { id: 'dev_w1', name: 'wear-edge-01', last_seen: null, created_at: '2026-12-08T15:00:00Z' },
  ],
  inventories: [
    {
      device_id: 'dev_w1',
      updated_at: '2026-12-08T15:00:00Z',
      inventory: {
        os_sdk: 28,
        app_version: '0.2.0',
        sensor_count: 42,
        battery: { pct: 84 },
        data_avail_bytes: 1_200_000_000,
      },
    },
  ],
  device_configs: [
    {
      device_id: 'dev_w1',
      desired_revision: 3,
      applied_revision: 2,
      ack_status: 'pending',
      updated_at: '2026-12-08T15:00:00Z',
      last_ack_at: '2026-12-08T14:50:00Z',
    },
  ],
  sessions: [
    {
      id: 'ws_001',
      device_id: 'dev_w1',
      device_pseudonym: 'wear-edge-01',
      profile: 'multimodal_exp',
      status: 'completed',
      started_at: '2026-12-08T15:10:00Z',
      ended_at: '2026-12-08T15:11:00Z',
      tz_offset_min: 330,
      streams: ['ppg_raw', 'accelerometer'],
      observed: {},
      battery_start: 85,
      battery_end: 84,
      analytics: {
        session_id: 'ws_001',
        computed_at: '2026-12-08T15:11:05Z',
        chunk_count: 3,
        chunk_fingerprint: 'fp_ws001',
        chunks_used: 3,
        chunks_missing: 0,
        chunks_failed: 0,
        hr_bpm_est: 74.2,
        hrv_rmssd_ms: 41.5,
        hrv_sdnn_ms: 52.0,
        ibi_count: 14,
        ibi_count_raw: 15,
        ppg_sqi: 0.91,
        ppg_bursts_analyzed: 1,
        ppg_nonfinite_samples: 0,
        motion_rms: 0.14,
        gps_distance_m: 120.4,
        steps_delta: 42,
        marker_count: 2,
      },
    },
  ],
  commands: [
    {
      id: 'wcmd_1',
      device_id: 'dev_w1',
      sequence: 1,
      action: 'show_prompt',
      parameters: { text: 'Energy check?' },
      issued_at: '2026-12-08T15:05:00Z',
      expires_at: '2026-12-08T15:10:00Z',
      status: 'acked',
      result: { detail: 'user_responded', choice: 'Focused' },
      acked_at: '2026-12-08T15:05:12Z',
    },
  ],
  audio_clips: [],
};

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
    min_version_code: 4,
    minimum: null,
    maximum: null,
    choices: null,
    radio_interval: false,
    ...opts,
  };
}

const specFixture: Record<string, WearableConfigKeySpec> = {
  profile: {
    type: 'enum',
    default: 'eco_continuous',
    scope: 'capture',
    min_version_code: 1,
    minimum: null,
    maximum: null,
    choices: ['eco_continuous', 'imu_50hz', 'imu_hr', 'multimodal_exp'],
    radio_interval: false,
  },
  sync_interval_min: intSpec(0, 0, 180, { min_version_code: 1, radio_interval: true }),
  command_poll_interval_min: intSpec(0, 0, 180, { radio_interval: true }),
  ppg_burst_interval_min: intSpec(15, 0, 120, { min_version_code: 1 }),
  ppg_burst_duration_sec: intSpec(20, 0, 300),
  ppg_burst_include_hr: boolSpec(true),
  ppg_burst_enabled: boolSpec(true),
  heart_rate_enabled: boolSpec(true),
  wrist_gating_enabled: boolSpec(true),
  wrist_off_readings_to_confirm: intSpec(2, 1, 10),
  wrist_off_confirm_sec: intSpec(60, 0, 3600),
  wrist_on_readings_to_confirm: intSpec(3, 1, 10),
  wrist_check_interval_min: intSpec(10, 1, 180),
  eco_store_and_forward: boolSpec(true, { min_version_code: 1 }),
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

const desiredConfigFixture: Record<string, unknown> = {
  profile: 'eco_continuous',
  sync_interval_min: 60,
  command_poll_interval_min: 0,
  ppg_burst_interval_min: 30,
  ppg_burst_duration_sec: 20,
  ppg_burst_include_hr: true,
  ppg_burst_enabled: true,
  heart_rate_enabled: true,
  wrist_gating_enabled: true,
  wrist_off_readings_to_confirm: 2,
  wrist_off_confirm_sec: 60,
  wrist_on_readings_to_confirm: 1,
  wrist_check_interval_min: 10,
  eco_store_and_forward: true,
  battery_saver_enabled: true,
  battery_low_pct: 15,
  battery_critical_pct: 8,
  analysis_hr_enabled: true,
  analysis_hrv_enabled: true,
  analysis_activity_enabled: true,
  analysis_steps_enabled: true,
  analysis_sleep_enabled: false,
  analysis_respiration_enabled: false,
  analysis_energy_enabled: false,
};

const deviceConfigFixture: WearableDeviceConfig = {
  device_id: 'dev_w1',
  config_revision: 3,
  desired_revision: 3,
  applied_revision: 2,
  config_schema: 1,
  desired_schema: 1,
  config: { ...desiredConfigFixture },
  desired_config: { ...desiredConfigFixture },
  overrides: { sync_interval_min: 60 },
  unsupported_keys: [],
  ack_status: 'pending',
  applied_config: { ...desiredConfigFixture, sync_interval_min: 30 },
  ack_detail: null,
  last_ack_at: '2026-12-08T14:50:00Z',
  updated_at: '2026-12-08T15:00:00Z',
  updated_by: 'u_test',
  spec: specFixture,
};

const configHistoryFixture = {
  device_id: 'dev_w1',
  history: [
    {
      id: 'wcfgh_2',
      user_id: 'u_test',
      device_id: 'dev_w1',
      revision: 2,
      config: { ...desiredConfigFixture, sync_interval_min: 30 },
      changed_keys: ['sync_interval_min'],
      source: 'api',
      note: null,
      created_at: '2026-12-08T14:00:00Z',
    },
  ],
};

const analysisFixture: WearableSessionAnalysis = {
  session_id: 'ws_001',
  computed_at: '2026-12-08T15:11:05Z',
  chunk_count: 3,
  chunk_fingerprint: 'fp_ws001',
  chunks_used: 3,
  chunks_missing: 0,
  chunks_failed: 0,
  ppg_bursts: 1,
  ppg_bursts_analyzed: 1,
  ppg_nonfinite_samples: 0,
  ibi_count_raw: 15,
  hr_bpm_est: 74.2,
  hw_hr_median_bpm: 75.0,
  hrv_rmssd_ms: 41.5,
  hrv_sdnn_ms: 52.0,
  ibi_count: 14,
  ppg_sqi: 0.91,
  motion_rms: 0.14,
  gps_distance_m: 120.4,
  steps_delta: 42,
  marker_count: 2,
  stream_counts: { ppg_raw: 1000 },
  series: {
    ppg_filtered: [
      [0.0, 100.0],
      [0.01, 120.0],
    ],
    hr_bpm: [[0.0, 74.0]],
    acc_mag: [[0.0, 9.8]],
    pressure: [],
    markers: [{ t_s: 2.5, u_ms: 1765200000000, seq: 1, code: 1 }],
    location: [],
  },
};

const commandFixture: WearableCommand = {
  id: 'wcmd_2',
  device_id: 'dev_w1',
  sequence: 2,
  action: 'haptic_pattern',
  parameters: { pattern_id: 'attention' },
  issued_at: '2026-12-08T15:12:00Z',
  expires_at: '2026-12-08T15:14:00Z',
  status: 'pending',
  result: null,
  acked_at: null,
};

function localISO(date: Date): string {
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

function daysAgoISO(daysAgo: number): string {
  const date = new Date();
  date.setDate(date.getDate() - daysAgo);
  return localISO(date);
}

function makeDailyDay(overrides: Partial<WearableDailyRollup> = {}): WearableDailyRollup {
  const today = daysAgoISO(0);
  return {
    date: today,
    local_date: today,
    tz_name: 'UTC+00:00',
    device_ids: ['dev_w1'],
    session_count: 2,
    chunk_count: 9,
    steps_delta: 8432,
    active_min: 52,
    worn_min: 1210,
    hr_mean: 71.2,
    hrv_rmssd_ms: 44.6,
    hrv_sdnn_ms: 52.1,
    coverage_pct: 86,
    sleep_tst_min: 425,
    sleep_spt_min: 467,
    sleep_efficiency: 91.4,
    waso_min: 38,
    awakenings: 2,
    sleep_onset_local: `${daysAgoISO(1)}T23:12:00+00:00`,
    sleep_wake_local: `${today}T06:58:00+00:00`,
    sleep_midpoint_local: `${today}T03:05:00+00:00`,
    sleep_validity: 'partial',
    activity_min: 52,
    sedentary_min: 610,
    light_min: 210,
    resting_hr_bpm: 58.2,
    resting_hr_n: 3,
    quality_tier: 'pass',
    algorithm_version: 'body-v1',
    computed_at: new Date().toISOString(),
    body: { moderate_min: 38, vigorous_min: 14 },
    ...overrides,
  };
}

function makeDailyResponse(todayOverrides: Partial<WearableDailyRollup> = {}) {
  const days: WearableDailyRollup[] = [];
  for (let ago = 6; ago >= 1; ago -= 1) {
    const date = daysAgoISO(ago);
    days.push(
      makeDailyDay({
        date,
        local_date: date,
        sleep_onset_local: `${daysAgoISO(ago + 1)}T23:20:00+00:00`,
        sleep_wake_local: `${date}T07:00:00+00:00`,
        steps_delta: 5000 + ago * 100,
        computed_at: new Date(Date.now() - ago * 86_400_000).toISOString(),
      }),
    );
  }
  days.push(makeDailyDay(todayOverrides));
  return {
    from_date: daysAgoISO(6),
    to_date: daysAgoISO(0),
    tz: 'UTC+00:00',
    days,
  };
}

const dailyResponseFixture = makeDailyResponse();

function makeSeriesFixture() {
  const [year, month, day] = daysAgoISO(0).split('-').map(Number);
  const points = [1, 2, 5, 9, 13, 18].map((hour, i) => ({
    t: Math.floor(Date.UTC(year, month - 1, day, hour) / 1000),
    t_ms: Date.UTC(year, month - 1, day, hour),
    value: 9.8 + i * 0.7,
  }));
  return {
    stream: 'acc_mag',
    from: `${daysAgoISO(0)}T00:00:00+00:00`,
    to: `${daysAgoISO(-1)}T00:00:00+00:00`,
    bucket_s: 3600,
    points,
  };
}

const seriesFixture = makeSeriesFixture();

const voiceClipsFixture: WearablesOverview['audio_clips'] = [
  {
    id: 'wclip_test_old_fail',
    device_id: 'dev_w1',
    session_id: null,
    duration_ms: 12_400,
    sample_rate: 16000,
    byte_size: 40_960,
    sha256: 'sha_fail',
    created_at: '2026-12-08T10:00:00Z',
    captured_utc_ms: 1765188000000,
    chain_id: null,
    part_index: 0,
    is_final: true,
    transcript_status: 'failed',
    transcript_text: null,
    transcript_error: 'STT worker timeout',
    note_id: null,
  },
  {
    id: 'wclip_test_2',
    device_id: 'dev_w1',
    session_id: 'ws_001',
    duration_ms: 19_700,
    sample_rate: 16000,
    byte_size: 65_536,
    sha256: 'sha_part2',
    created_at: '2026-12-08T15:02:00Z',
    captured_utc_ms: 1765206120000,
    chain_id: 'wchain_test_1',
    part_index: 1,
    is_final: true,
    transcript_status: 'done',
    transcript_text: 'after the afternoon walk.',
    transcript_error: null,
    note_id: 'note_test_1',
  },
  {
    id: 'wclip_test_1',
    device_id: 'dev_w1',
    session_id: 'ws_001',
    duration_ms: 120_000,
    sample_rate: 16000,
    byte_size: 384_000,
    sha256: 'sha_part1',
    created_at: '2026-12-08T15:00:00Z',
    captured_utc_ms: 1765206000000,
    chain_id: 'wchain_test_1',
    part_index: 0,
    is_final: false,
    transcript_status: 'done',
    transcript_text: 'Feeling steady',
    transcript_error: null,
    note_id: 'note_test_1',
  },
];

function createMockApi(overrides: Partial<WearablesApi> = {}): WearablesApi {
  return {
    getOverview: vi.fn().mockResolvedValue(overviewFixture),
    getSessionAnalysis: vi.fn().mockResolvedValue(analysisFixture),
    analyzeSession: vi.fn().mockResolvedValue(analysisFixture),
    mintPairCode: vi
      .fn()
      .mockResolvedValue({ code: 'abcdef1234567890abcdef1234567890', expires_sec: 300 }),
    sendCommand: vi.fn().mockResolvedValue(commandFixture),
    fetchAudioBlob: vi.fn(),
    getDeviceConfig: vi.fn().mockResolvedValue(deviceConfigFixture),
    putDeviceConfig: vi.fn().mockResolvedValue({
      ...deviceConfigFixture,
      desired_revision: 4,
      config_revision: 4,
    }),
    getConfigHistory: vi.fn().mockResolvedValue(configHistoryFixture),
    rollbackConfig: vi.fn().mockResolvedValue(deviceConfigFixture),
    getConfigSpec: vi.fn().mockResolvedValue({
      config_schema: 1,
      min_app_version_code: 4,
      spec: specFixture,
    }),
    getDaily: vi.fn().mockResolvedValue(dailyResponseFixture),
    getTrends: vi.fn().mockResolvedValue({
      metric: 'hrv_rmssd_ms',
      from_date: daysAgoISO(83),
      to_date: daysAgoISO(0),
      tz: 'UTC+00:00',
      weeks: 12,
      days: [{ date: daysAgoISO(0), value: 44.6 }],
    }),
    getSeries: vi.fn().mockResolvedValue(seriesFixture),
    ...overrides,
  };
}

function openTab(name: 'Today' | 'Sessions' | 'Notes' | 'Watch') {
  fireEvent.click(screen.getByRole('tab', { name: new RegExp(`^${name}`) }));
}

function openDetails(summaryText: string | RegExp) {
  const summary = screen.getByText(summaryText);
  const details = summary.closest('details');
  if (details && !details.open) fireEvent.click(summary);
  return details;
}

function openAdvancedSection() {
  openTab('Watch');
}

async function waitForDeviceSelection() {
  openAdvancedSection();
  await waitFor(() =>
    expect(screen.getByRole('button', { name: 'Attention' })).toBeEnabled(),
  );
}

function resetUrl() {
  window.history.replaceState(null, '', '/wearables');
}

async function waitForConfigPanel() {
  await waitForDeviceSelection();
  await screen.findByRole('button', { name: 'Save device config' });
  await waitFor(() =>
    expect(screen.getByLabelText('Sync interval (min)')).toBeEnabled(),
  );
}

describe('WearablesShell', () => {
  afterEach(() => {
    cleanup();
    resetUrl();
  });

  it('renders watch overview, session DSP analytics, and dispatches prompt/haptic commands', async () => {
    const mockApi = createMockApi();

    render(<WearablesShell api={mockApi} />);

    openTab('Sessions');
    await waitFor(() => expect(screen.getByText('74.2 bpm')).toBeInTheDocument());
    expect(screen.getByText('41.5 ms')).toBeInTheDocument();

    openTab('Watch');
    expect(await screen.findByText('Reply: Focused')).toBeInTheDocument();
    expect(screen.getByText(/42 sensors/)).toBeInTheDocument();

    await waitForDeviceSelection();
    openDetails('Developer tools · Haptics & Prompts');
    fireEvent.click(screen.getByRole('button', { name: 'Attention' }));
    await waitFor(() =>
      expect(mockApi.sendCommand).toHaveBeenCalledWith(
        expect.objectContaining({
          device_id: 'dev_w1',
          action: 'haptic_pattern',
          parameters: { pattern_id: 'attention' },
        }),
      ),
    );

    openDetails('Pair a new watch');
    fireEvent.click(screen.getByRole('button', { name: 'Mint Watch Pairing Code' }));
    await waitFor(() =>
      expect(screen.getByText('abcdef1234567890abcdef1234567890')).toBeInTheDocument(),
    );
  });

  it('sends exact partial PUT payloads for both Eco presets and manual sync, refetching the overview', async () => {
    const mockApi = createMockApi();
    render(<WearablesShell api={mockApi} />);
    await waitForConfigPanel();
    expect(mockApi.getOverview).toHaveBeenCalledTimes(1);
    expect(mockApi.getDeviceConfig).toHaveBeenCalledWith('dev_w1');

    fireEvent.click(screen.getByRole('button', { name: 'Eco 30m Sync' }));
    await waitFor(() =>
      expect(mockApi.putDeviceConfig).toHaveBeenCalledWith(
        'dev_w1',
        {
          sync_interval_min: 30,
          ppg_burst_interval_min: 15,
          eco_store_and_forward: true,
        },
        { base_revision: 3 },
      ),
    );
    expect(mockApi.sendCommand).not.toHaveBeenCalledWith(
      expect.objectContaining({ action: 'set_config' }),
    );
    await waitFor(() => expect(mockApi.getOverview).toHaveBeenCalledTimes(2));

    fireEvent.click(screen.getByRole('button', { name: 'Eco 60m Sync' }));
    await waitFor(() =>
      expect(mockApi.putDeviceConfig).toHaveBeenLastCalledWith(
        'dev_w1',
        {
          sync_interval_min: 60,
          ppg_burst_interval_min: 30,
          eco_store_and_forward: true,
        },
        { base_revision: 3 },
      ),
    );
    await waitFor(() => expect(mockApi.getOverview).toHaveBeenCalledTimes(3));

    fireEvent.click(screen.getByRole('button', { name: 'Manual sync' }));
    await waitFor(() =>
      expect(mockApi.putDeviceConfig).toHaveBeenLastCalledWith(
        'dev_w1',
        { sync_interval_min: 0 },
        { base_revision: 3 },
      ),
    );
    await waitFor(() => expect(mockApi.getOverview).toHaveBeenCalledTimes(4));
  });

  it('renders desired vs applied revisions, section bounds, and effective cadence warning', async () => {
    const mockApi = createMockApi();
    render(<WearablesShell api={mockApi} />);
    await waitForConfigPanel();

    expect(screen.getByText(/Desired v3/)).toBeInTheDocument();
    expect(screen.getByText(/Applied v2/)).toBeInTheDocument();
    expect(screen.getByText(/Desired v3.*pending/)).toBeInTheDocument();
    expect(screen.getByText(/Last ack/)).toBeInTheDocument();
    expect(screen.getByText("Changes apply on the watch's next sync.")).toBeInTheDocument();
    // Bounds/hints come from the server spec fixture.
    expect(screen.getAllByText(/0 = Manual/).length).toBeGreaterThan(0);
    expect(screen.getByLabelText('Capture profile')).toHaveValue('eco_continuous');

    fireEvent.change(screen.getByLabelText('Command poll interval (min)'), {
      target: { value: '15' },
    });
    expect(screen.getByText(/shorter than sync interval/)).toBeInTheDocument();
    expect(screen.getByText(/Effective radio cadence:/)).toBeInTheDocument();
  });

  it('save sends exact dirty overrides with base_revision', async () => {
    const mockApi = createMockApi();
    render(<WearablesShell api={mockApi} />);
    await waitForConfigPanel();

    fireEvent.change(screen.getByLabelText('Sync interval (min)'), {
      target: { value: '30' },
    });
    fireEvent.change(screen.getByLabelText('Capture profile'), {
      target: { value: 'imu_hr' },
    });
    fireEvent.click(screen.getByLabelText('Include HR in PPG bursts'), {
      // fireEvent.click on a checkbox toggles it via the change handler path
    });
    // Toggle explicitly off (desired fixture has it on).
    fireEvent.change(screen.getByLabelText('Include HR in PPG bursts'), {
      target: { checked: false },
    });

    fireEvent.click(screen.getByRole('button', { name: 'Save device config' }));
    await waitFor(() =>
      expect(mockApi.putDeviceConfig).toHaveBeenCalledWith(
        'dev_w1',
        { sync_interval_min: 30, profile: 'imu_hr', ppg_burst_include_hr: false },
        { base_revision: 3 },
      ),
    );
  });

  it('surfaces a 409 conflict inline with a retry that re-saves', async () => {
    const conflict = Object.assign(
      new Error('config revision conflict: base_revision is stale'),
      { status: 409 },
    );
    const mockApi = createMockApi({
      putDeviceConfig: vi
        .fn()
        .mockRejectedValueOnce(conflict)
        .mockResolvedValue({ ...deviceConfigFixture, desired_revision: 4 }),
    });
    render(<WearablesShell api={mockApi} />);
    await waitForConfigPanel();

    fireEvent.change(screen.getByLabelText('Sync interval (min)'), {
      target: { value: '30' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save device config' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(/conflict|stale/i);
    fireEvent.click(screen.getByRole('button', { name: 'Retry save' }));
    await waitFor(() =>
      expect(mockApi.putDeviceConfig).toHaveBeenCalledTimes(2),
    );
    expect(mockApi.putDeviceConfig).toHaveBeenLastCalledWith(
      'dev_w1',
      { sync_interval_min: 30 },
      { base_revision: 3 },
    );
  });

  it('disables unsupported keys with an explanation', async () => {
    const mockApi = createMockApi({
      getDeviceConfig: vi.fn().mockResolvedValue({
        ...deviceConfigFixture,
        unsupported_keys: ['ppg_burst_duration_sec'],
      }),
    });
    render(<WearablesShell api={mockApi} />);
    await waitForConfigPanel();

    expect(screen.getByLabelText('PPG burst duration (sec)')).toBeDisabled();
    expect(screen.getByText(/ppg_burst_duration_sec/)).toBeInTheDocument();
    expect(screen.getByText(/not supported/i)).toBeInTheDocument();
    expect(screen.getByLabelText('Sync interval (min)')).toBeEnabled();
  });

  it('shows the legacy wake-hint note when the PUT enqueues one', async () => {
    const mockApi = createMockApi({
      putDeviceConfig: vi.fn().mockResolvedValue({
        ...deviceConfigFixture,
        desired_revision: 4,
        legacy_wake_hint_enqueued: true,
        legacy_command_id: 'wcmd_legacy1',
      }),
    });
    render(<WearablesShell api={mockApi} />);
    await waitForConfigPanel();

    fireEvent.change(screen.getByLabelText('Sync interval (min)'), {
      target: { value: '30' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save device config' }));

    expect(
      await screen.findByText(/Legacy wake hint enqueued.*wcmd_legacy1/),
    ).toBeInTheDocument();
  });

  it('rolls back to a historical revision from history', async () => {
    const mockApi = createMockApi();
    render(<WearablesShell api={mockApi} />);
    await waitForConfigPanel();

    const rollback = await screen.findByRole('button', { name: /Rollback to v2/ });
    fireEvent.click(rollback);
    await waitFor(() => expect(mockApi.rollbackConfig).toHaveBeenCalledWith('dev_w1', 2));
  });

  it('parses comma-separated prompt options and refuses an empty prompt', async () => {
    const mockApi = createMockApi();
    render(<WearablesShell api={mockApi} />);
    await waitForDeviceSelection();
    openDetails('Developer tools · Haptics & Prompts');

    fireEvent.change(screen.getByLabelText('Wrist prompt text'), {
      target: { value: '  Hydrate?  ' },
    });
    fireEvent.change(screen.getByLabelText('Prompt options'), {
      target: { value: ' Yes , No ,, Maybe , Later, Extra ' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Send Prompt' }));

    await waitFor(() =>
      expect(mockApi.sendCommand).toHaveBeenCalledWith({
        device_id: 'dev_w1',
        action: 'show_prompt',
        parameters: { text: 'Hydrate?', options: ['Yes', 'No', 'Maybe', 'Later'] },
        ttl_sec: 300,
      }),
    );

    fireEvent.change(screen.getByLabelText('Wrist prompt text'), {
      target: { value: '   ' },
    });
    expect(screen.getByRole('button', { name: 'Send Prompt' })).toBeDisabled();
  });

  it('renders an explicit error with a Retry button when the overview request fails', async () => {
    const mockApi = createMockApi({
      getOverview: vi.fn().mockRejectedValue(new Error('overview unavailable')),
    });
    render(<WearablesShell api={mockApi} />);

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('overview unavailable');
    openTab('Sessions');
    expect(
      await screen.findByText("Couldn't load sessions. Use Retry above to try again."),
    ).toBeInTheDocument();
    openTab('Watch');
    expect(
      await screen.findByText("Couldn't load commands. Use Retry above to try again."),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(mockApi.getOverview).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(mockApi.getDaily).toHaveBeenCalledTimes(2));
  });

  it('keeps analysis errors scoped to the selected session', async () => {
    const mockApi = createMockApi({
      getSessionAnalysis: vi.fn().mockRejectedValue(new Error('processing failed')),
    });
    render(<WearablesShell api={mockApi} />);
    openTab('Sessions');

    expect(await screen.findByText(/Analysis failed for ws_001: processing failed/)).toBeInTheDocument();
  });

  it('re-analyzes the selected session and refreshes the overview', async () => {
    const mockApi = createMockApi();
    render(<WearablesShell api={mockApi} />);
    openTab('Sessions');

    const reanalyze = await screen.findByRole('button', { name: 'Re-analyze' });
    expect(screen.getByText('ws_001')).toBeInTheDocument();
    expect(screen.getByText(/Multimodal ·/)).toBeInTheDocument();
    fireEvent.click(reanalyze);

    await waitFor(() =>
      expect(mockApi.analyzeSession).toHaveBeenCalledWith(
        'ws_001',
        expect.objectContaining({ signal: expect.any(AbortSignal) }),
      ),
    );
    await waitFor(() => expect(mockApi.getOverview).toHaveBeenCalledTimes(2));
  });

  it('marks pending commands past their TTL as expired and shows their JSON params', async () => {
    const overview: WearablesOverview = {
      ...overviewFixture,
      commands: [
        {
          ...commandFixture,
          action: 'set_config',
          parameters: { sync_interval_min: 30, ppg_burst_interval_min: 15 },
          expires_at: '2020-01-01T00:00:00Z',
        },
      ],
    };
    const mockApi = createMockApi({ getOverview: vi.fn().mockResolvedValue(overview) });
    render(<WearablesShell api={mockApi} />);
    openTab('Watch');

    expect(await screen.findByText('expired')).toBeInTheDocument();
    expect(screen.queryByText('pending')).not.toBeInTheDocument();
    expect(screen.getByText('No pending commands')).toBeInTheDocument();
    expect(screen.queryByText('1 pending command')).not.toBeInTheDocument();
    const watchTab = screen.getByRole('tab', { name: /^Watch/ });
    expect(within(watchTab).queryByText(/pending commands/)).not.toBeInTheDocument();
    expect(screen.getByText('Sync 30m · PPG 15m')).toBeInTheDocument();
  });

  it('renders Today cards from the daily rollup with an estimated label for a partial night', async () => {
    const mockApi = createMockApi();
    render(<WearablesShell api={mockApi} />);

    expect(await screen.findByText('7h 05m')).toBeInTheDocument();
    expect(screen.getByText('estimated')).toBeInTheDocument();
    const todayCard = screen.getByLabelText('Today summary');
    expect(within(todayCard).getByText('Efficiency')).toBeInTheDocument();
    expect(within(todayCard).getByText('91%')).toBeInTheDocument();
    expect(screen.getByText('8,432 steps')).toBeInTheDocument();
    expect(screen.getByText(/Active 52m/)).toBeInTheDocument();
    expect(screen.getByText(/Sedentary 10h 10m/)).toBeInTheDocument();
    expect(screen.getByText('58 bpm')).toBeInTheDocument();
    expect(screen.getByText(/HRV \(pooled\) 44\.6 ms/)).toBeInTheDocument();
    expect(screen.getByText(/Coverage 86%/)).toBeInTheDocument();
    expect(screen.getByTestId('day-timeline')).toBeInTheDocument();
    expect(mockApi.getSeries).toHaveBeenCalledWith(
      expect.objectContaining({ stream: 'acc_mag', bucket_s: 3600, max_points: 24 }),
      expect.anything(),
    );
  });

  it('labels a fully-scored night as scored, not estimated', async () => {
    const mockApi = createMockApi({
      getDaily: vi
        .fn()
        .mockResolvedValue(
          makeDailyResponse({ sleep_validity: 'ok', quality_tier: 'pass', coverage_pct: 95 }),
        ),
    });
    render(<WearablesShell api={mockApi} />);

    expect(await screen.findByText('scored night')).toBeInTheDocument();
    expect(screen.queryByText('estimated')).not.toBeInTheDocument();
  });

  it('excludes partial and invalid nights from the headline sleep median', async () => {
    const priorSpecs: Array<{ ago: number; sleep_tst_min: number; sleep_validity: string }> = [
      { ago: 7, sleep_tst_min: 420, sleep_validity: 'ok' },
      { ago: 6, sleep_tst_min: 420, sleep_validity: 'ok' },
      { ago: 5, sleep_tst_min: 420, sleep_validity: 'ok' },
      { ago: 4, sleep_tst_min: 151, sleep_validity: 'partial' },
      { ago: 3, sleep_tst_min: 151, sleep_validity: 'Partial' },
      { ago: 2, sleep_tst_min: 151, sleep_validity: 'invalid' },
      { ago: 1, sleep_tst_min: 151, sleep_validity: 'partial' },
    ];
    const days = priorSpecs.map(({ ago, ...spec }) =>
      makeDailyDay({
        date: daysAgoISO(ago),
        local_date: daysAgoISO(ago),
        sleep_onset_local: `${daysAgoISO(ago + 1)}T23:20:00+00:00`,
        sleep_wake_local: `${daysAgoISO(ago)}T07:00:00+00:00`,
        ...spec,
      }),
    );
    days.push(
      makeDailyDay({
        sleep_tst_min: 480,
        sleep_validity: 'ok',
        quality_tier: 'pass',
        coverage_pct: 95,
      }),
    );
    const mockApi = createMockApi({
      getDaily: vi.fn().mockResolvedValue({
        from_date: daysAgoISO(7),
        to_date: daysAgoISO(0),
        tz: 'UTC+00:00',
        days,
      }),
    });
    render(<WearablesShell api={mockApi} />);

    // Only the three 'ok' 420m nights count: median is 7h 00m, not the
    // ~4h 46m median the 151m partial nights would drag it to.
    expect(await screen.findByText('Typical 7h 00m · +1h 00m vs usual')).toBeInTheDocument();
    expect(screen.getAllByText('Typ. 7h 00m').length).toBeGreaterThan(0);
    expect(screen.queryByText(/Typ\. 4h 46m/)).not.toBeInTheDocument();
  });

  it('shows not enough history when only partial nights precede the selected day', async () => {
    // Default fixture: every prior night is 'partial', so no valid nights
    // remain for the headline median once partials are excluded.
    const mockApi = createMockApi();
    render(<WearablesShell api={mockApi} />);

    expect(await screen.findByText('Typical — not enough history yet')).toBeInTheDocument();
    expect(screen.getByText('Not enough history')).toBeInTheDocument();
  });

  it('renders Not recorded / No reliable reading for null daily metrics, never 0', async () => {
    const mockApi = createMockApi({
      getDaily: vi.fn().mockResolvedValue(
        makeDailyResponse({
          steps_delta: null,
          activity_min: null,
          active_min: null,
          sedentary_min: null,
          light_min: null,
          resting_hr_bpm: null,
          resting_hr_n: 0,
          hrv_rmssd_ms: null,
          sleep_tst_min: null,
          sleep_efficiency: null,
          waso_min: null,
          awakenings: null,
          sleep_validity: 'none',
          coverage_pct: null,
          quality_tier: 'none',
          worn_min: null,
          body: { moderate_min: null, vigorous_min: null, nightly_rmssd_ms: null },
        }),
      ),
    });
    render(<WearablesShell api={mockApi} />);

    await screen.findByText(/no sleep scored/);
    expect(screen.getAllByText('Not recorded').length).toBeGreaterThanOrEqual(2);
    expect(screen.getAllByText('No reliable reading').length).toBeGreaterThanOrEqual(1);
    expect(screen.queryByText('0 bpm')).not.toBeInTheDocument();
    expect(screen.queryByText('0 ms')).not.toBeInTheDocument();
    expect(screen.queryByText('0 steps')).not.toBeInTheDocument();
  });

  it('renders Not recorded in the session grid when analysis values are null', async () => {
    const mockApi = createMockApi({
      getSessionAnalysis: vi.fn().mockResolvedValue({
        ...analysisFixture,
        hr_bpm_est: null,
        hrv_rmssd_ms: null,
        steps_delta: null,
      }),
    });
    render(<WearablesShell api={mockApi} />);
    openTab('Sessions');

    expect(await screen.findByText('Not recorded / 120.4m')).toBeInTheDocument();
    expect(screen.queryByText('0 / 120.4m')).not.toBeInTheDocument();
    expect(screen.queryByText('0 ms')).not.toBeInTheDocument();
  });

  function mockApiAt(instantISO: string): WearablesApi {
    const overview: WearablesOverview = {
      ...overviewFixture,
      devices: [{ ...overviewFixture.devices[0], last_seen: instantISO }],
      inventories: [{ ...overviewFixture.inventories[0], updated_at: instantISO }],
    };
    const daily = makeDailyResponse();
    return createMockApi({
      getOverview: vi.fn().mockResolvedValue(overview),
      getDaily: vi.fn().mockResolvedValue({
        ...daily,
        days: daily.days.map((d) => ({ ...d, computed_at: instantISO })),
      }),
    });
  }

  it('shows a fresh freshness banner for a recent sync', async () => {
    const iso = new Date(Date.now() - 12 * 60_000).toISOString();
    render(<WearablesShell api={mockApiAt(iso)} />);

    const banner = await screen.findByTestId('freshness-banner');
    expect(banner).toHaveAttribute('data-freshness', 'fresh');
    expect(banner).toHaveTextContent('Synced 12m ago');
  });

  it('shows an amber stale freshness state after 6h with a plain hint', async () => {
    const iso = new Date(Date.now() - 8 * 3_600_000).toISOString();
    render(<WearablesShell api={mockApiAt(iso)} />);

    const banner = await screen.findByTestId('freshness-banner');
    expect(banner).toHaveAttribute('data-freshness', 'stale');
    expect(banner).toHaveTextContent(/Last synced 8h ago — may be stale/);
    expect(banner).toHaveTextContent(/SYNC NOW/);
  });

  it('shows a red very-stale freshness state after 24h', async () => {
    const iso = new Date(Date.now() - 3 * 86_400_000).toISOString();
    render(<WearablesShell api={mockApiAt(iso)} />);

    const banner = await screen.findByTestId('freshness-banner');
    expect(banner).toHaveAttribute('data-freshness', 'very-stale');
    expect(banner).toHaveTextContent(/Not synced since/);
  });

  it('shows an unknown freshness state when nothing has synced yet', async () => {
    const overview: WearablesOverview = {
      ...overviewFixture,
      devices: [{ ...overviewFixture.devices[0], last_seen: null }],
      inventories: [],
    };
    const daily = makeDailyResponse();
    const mockApi = createMockApi({
      getOverview: vi.fn().mockResolvedValue(overview),
      getDaily: vi.fn().mockResolvedValue({
        ...daily,
        days: daily.days.map((d) => ({ ...d, computed_at: null })),
      }),
    });
    render(<WearablesShell api={mockApi} />);

    const banner = await screen.findByTestId('freshness-banner');
    expect(banner).toHaveAttribute('data-freshness', 'unknown');
    expect(banner).toHaveTextContent('No sync recorded yet.');
  });

  it('renders the four-tab layout with Today selected by default and collapsed developer tools on Watch', async () => {
    const mockApi = createMockApi();
    render(<WearablesShell api={mockApi} />);

    const todayTab = screen.getByRole('tab', { name: /^Today/ });
    expect(todayTab).toHaveAttribute('aria-selected', 'true');
    for (const name of ['Sessions', 'Notes', 'Watch'] as const) {
      expect(screen.getByRole('tab', { name: new RegExp(`^${name}`) })).toHaveAttribute(
        'aria-selected',
        'false',
      );
    }

    const tabs = screen.getAllByRole('tab');
    const panel = screen.getByRole('tabpanel');
    expect(panel).toHaveAttribute('id', 'wearables-panel');
    expect(panel).toHaveAttribute('aria-labelledby', todayTab.id);
    for (const tab of tabs) {
      const controls = tab.getAttribute('aria-controls');
      expect(controls).toBe('wearables-panel');
      expect(document.getElementById(controls!)).toBe(panel);
    }

    openTab('Notes');
    expect(await screen.findByText('Watch Voice Notes')).toBeInTheDocument();
    const notesTab = screen.getByRole('tab', { name: /^Notes/ });
    expect(screen.getByRole('tabpanel')).toHaveAttribute('id', 'wearables-panel');
    expect(screen.getByRole('tabpanel')).toHaveAttribute('aria-labelledby', notesTab.id);

    openTab('Watch');
    expect(await screen.findByText('Watch Edge Node Status')).toBeInTheDocument();
    const devToolsSummary = screen.getByText('Developer tools · Haptics & Prompts');
    const devTools = devToolsSummary.closest('details');
    expect(devTools).not.toBeNull();
    expect(devTools?.open).toBe(false);
    expect(screen.getByText('Pair a new watch')).toBeInTheDocument();
  });

  it('hydrates device/session/date/tab from the URL and pushes entries on change', async () => {
    const secondSession = {
      ...overviewFixture.sessions[0],
      id: 'ws_002',
      profile: 'gps_imu',
      started_at: '2026-12-08T16:10:00Z',
    };
    const overview: WearablesOverview = {
      ...overviewFixture,
      sessions: [overviewFixture.sessions[0], secondSession],
    };
    const mockApi = createMockApi({ getOverview: vi.fn().mockResolvedValue(overview) });
    window.history.replaceState(
      null,
      '',
      `/wearables?session=ws_001&device=dev_w1&date=${daysAgoISO(2)}&tab=sessions`,
    );
    render(<WearablesShell api={mockApi} />);

    expect(screen.getByRole('tab', { name: /^Sessions/ })).toHaveAttribute(
      'aria-selected',
      'true',
    );
    await screen.findByText('74.2 bpm');
    expect(mockApi.getDaily).toHaveBeenCalledWith(
      expect.objectContaining({ to: daysAgoISO(2) }),
      expect.anything(),
    );
    expect(mockApi.getSessionAnalysis).toHaveBeenCalledWith('ws_001');

    // Tapping the already-active tab or already-selected session must not
    // push duplicate history entries or rewrite the URL.
    const historyBeforeNoop = window.history.length;
    const searchBeforeNoop = window.location.search;
    openTab('Sessions');
    fireEvent.click(screen.getByRole('button', { name: /multimodal_exp/i }));
    expect(window.history.length).toBe(historyBeforeNoop);
    expect(window.location.search).toBe(searchBeforeNoop);

    const historyBeforeSessionChange = window.history.length;
    fireEvent.click(screen.getByRole('button', { name: /gps_imu/i }));
    await waitFor(() => expect(window.location.search).toContain('session=ws_002'));
    expect(window.history.length).toBe(historyBeforeSessionChange + 1);
    expect(window.location.search).toContain(`date=${daysAgoISO(2)}`);
    expect(window.location.search).toContain('tab=sessions');

    const historyBeforeTabChange = window.history.length;
    openTab('Notes');
    await waitFor(() => expect(window.location.search).toContain('tab=notes'));
    expect(window.history.length).toBe(historyBeforeTabChange + 1);
    expect(screen.getByRole('tab', { name: /^Notes/ })).toHaveAttribute(
      'aria-selected',
      'true',
    );
    expect(window.location.search).toContain('session=ws_002');

    window.history.replaceState(
      null,
      '',
      `/wearables?session=ws_001&device=dev_w1&date=${daysAgoISO(2)}&tab=sessions`,
    );
    fireEvent(window, new Event('popstate'));
    await waitFor(() =>
      expect(mockApi.getSessionAnalysis).toHaveBeenLastCalledWith('ws_001'),
    );
    await waitFor(() =>
      expect(screen.getByRole('tab', { name: /^Sessions/ })).toHaveAttribute(
        'aria-selected',
        'true',
      ),
    );

    openTab('Today');
    await waitFor(() => expect(window.location.search).toContain('tab=today'));
    fireEvent.change(screen.getByLabelText('Daily summary date'), {
      target: { value: daysAgoISO(4) },
    });
    await waitFor(() =>
      expect(window.location.search).toContain(`date=${daysAgoISO(4)}`),
    );
  });

  it('falls back gracefully from invalid URL params', async () => {
    const mockApi = createMockApi();
    window.history.replaceState(
      null,
      '',
      '/wearables?session=nope&device=nope&date=2099-01-01&tab=bogus',
    );
    render(<WearablesShell api={mockApi} />);

    expect(screen.getByRole('tab', { name: /^Today/ })).toHaveAttribute(
      'aria-selected',
      'true',
    );
    await waitFor(() =>
      expect(screen.getByLabelText('Daily summary date')).toHaveValue(daysAgoISO(0)),
    );
    // Invalid params are scrubbed from the URL once the overview resolves.
    await waitFor(() => expect(window.location.search).toContain('session=ws_001'));
    expect(window.location.search).not.toContain('nope');
    expect(window.location.search).not.toContain('2099');
    expect(window.location.search).not.toContain('bogus');

    openTab('Sessions');
    await screen.findByText('74.2 bpm');
    expect(mockApi.getSessionAnalysis).toHaveBeenCalledWith('ws_001');
    expect(mockApi.getDaily).toHaveBeenCalledWith(
      expect.objectContaining({ to: daysAgoISO(0) }),
      expect.anything(),
    );
  });

  it('shows a daily error with a retry that reloads the summary', async () => {
    const mockApi = createMockApi({
      getDaily: vi
        .fn()
        .mockRejectedValueOnce(new Error('daily unavailable'))
        .mockResolvedValue(dailyResponseFixture),
    });
    render(<WearablesShell api={mockApi} />);

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(/Daily summary unavailable.*daily unavailable/);
    fireEvent.click(screen.getByRole('button', { name: 'Retry daily summary' }));
    expect(await screen.findByText('8,432 steps')).toBeInTheDocument();
    await waitFor(() => expect(mockApi.getDaily).toHaveBeenCalledTimes(2));
  });

  it('shows the lazy chart loading fallback before the chart mounts', async () => {
    const mockApi = createMockApi();
    render(<WearablesShell api={mockApi} />);
    openTab('Sessions');

    await screen.findByText('74.2 bpm');
    expect(screen.getByText('Loading chart…')).toBeInTheDocument();
    expect(await screen.findByRole('tab', { name: /Filtered Optical PPG/ })).toBeInTheDocument();
  });

  it('polls every 25s only while a command is pending and stops after ack', async () => {
    vi.useFakeTimers();
    const visibilitySpy = vi
      .spyOn(document, 'visibilityState', 'get')
      .mockReturnValue('visible');
    async function flushAsync() {
      await act(async () => {
        for (let i = 0; i < 10; i += 1) await Promise.resolve();
      });
    }
    try {
      const futureExpiry = new Date(Date.now() + 3_600_000).toISOString();
      const pendingOverview: WearablesOverview = {
        ...overviewFixture,
        commands: [
          { ...commandFixture, status: 'pending', expires_at: futureExpiry, acked_at: null, result: null },
        ],
      };
      const ackedOverview: WearablesOverview = {
        ...overviewFixture,
        commands: [
          {
            ...commandFixture,
            status: 'acked',
            expires_at: futureExpiry,
            acked_at: new Date().toISOString(),
            result: { choice: 'Focused' },
          },
        ],
      };
      const getOverview = vi
        .fn()
        .mockResolvedValueOnce(pendingOverview)
        .mockResolvedValue(ackedOverview);
      const mockApi = createMockApi({ getOverview });
      render(<WearablesShell api={mockApi} />);
      await flushAsync();
      expect(getOverview).toHaveBeenCalledTimes(1);

      await act(async () => {
        vi.advanceTimersByTime(25_000);
        await Promise.resolve();
      });
      await flushAsync();
      expect(getOverview).toHaveBeenCalledTimes(2);

      await act(async () => {
        vi.advanceTimersByTime(50_000);
        await Promise.resolve();
      });
      await flushAsync();
      expect(getOverview).toHaveBeenCalledTimes(2);
    } finally {
      visibilitySpy.mockRestore();
      vi.useRealTimers();
    }
  });

  it('copies the pairing command to the clipboard', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    });
    const mockApi = createMockApi();
    render(<WearablesShell api={mockApi} />);
    await waitForDeviceSelection();
    openDetails('Pair a new watch');

    fireEvent.click(screen.getByRole('button', { name: 'Mint Watch Pairing Code' }));
    const copyButton = await screen.findByRole('button', { name: /Copy pairing command/ });
    fireEvent.click(copyButton);

    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
    expect(writeText.mock.calls[0][0]).toContain('pair-watch.sh');
    expect(writeText.mock.calls[0][0]).toContain('abcdef1234567890abcdef1234567890');
    expect(await screen.findByRole('button', { name: 'Copied' })).toBeInTheDocument();
  });

  async function flushMicrotasks() {
    await act(async () => {
      for (let i = 0; i < 20; i += 1) await Promise.resolve();
    });
  }

  const pendingStub = {
    session_id: 'ws_001',
    status: 'pending' as const,
    pending: true as const,
    stale: true,
  };

  it('renders cadence and longest-bout tiles from server body field names', async () => {
    const mockApi = createMockApi({
      getDaily: vi.fn().mockResolvedValue(
        makeDailyResponse({
          body: {
            moderate_min: 38,
            vigorous_min: 14,
            cadence_steps_min: 102,
            sedentary_longest_bout_min: 95,
            nightly_rmssd_ms: 39.2,
            nightly_log_rmssd: 3.66,
          },
        }),
      ),
    });
    render(<WearablesShell api={mockApi} />);

    expect(await screen.findByText(/Cadence 102 spm.*Longest bout 1h 35m/)).toBeInTheDocument();
    expect(screen.getByText(/Nightly HRV 39\.2 ms/)).toBeInTheDocument();
  });

  it('defaults wrist_on_readings_to_confirm to 3 when no server spec is available', async () => {
    const desired = { ...desiredConfigFixture };
    delete desired.wrist_on_readings_to_confirm;
    const cfg = { ...desiredConfigFixture };
    delete cfg.wrist_on_readings_to_confirm;
    const mockApi = createMockApi({
      getDeviceConfig: vi.fn().mockResolvedValue({
        ...deviceConfigFixture,
        spec: undefined,
        config: cfg,
        desired_config: desired,
      }),
      getConfigSpec: vi.fn().mockRejectedValue(new Error('no spec')),
    });
    render(<WearablesShell api={mockApi} />);
    await waitForConfigPanel();

    expect(screen.getByLabelText('Wrist on readings to confirm')).toHaveValue(3);
  });

  it('shows previous data while a 202 re-analysis polls, then renders the completed analysis', async () => {
    vi.useFakeTimers();
    try {
      const getSessionAnalysis = vi
        .fn()
        .mockResolvedValueOnce(analysisFixture)
        .mockResolvedValueOnce({ ...analysisFixture, pending: true, stale: true })
        .mockResolvedValue({ ...analysisFixture, hr_bpm_est: 88.8, pending: false, stale: false });
      const analyzeSession = vi.fn().mockResolvedValue(pendingStub);
      const mockApi = createMockApi({ getSessionAnalysis, analyzeSession });
      render(<WearablesShell api={mockApi} />);
      openTab('Sessions');
      await flushMicrotasks();
      expect(screen.getByText('74.2 bpm')).toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: 'Re-analyze' }));
      await flushMicrotasks();

      // Pending UI: previous data stays visible, stub is never stored as data.
      expect(screen.getByText(/Recalculating.*showing previous results/)).toBeInTheDocument();
      expect(screen.getByText('74.2 bpm')).toBeInTheDocument();
      expect(analyzeSession).toHaveBeenCalledWith(
        'ws_001',
        expect.objectContaining({ signal: expect.any(AbortSignal) }),
      );

      await act(async () => {
        await vi.advanceTimersByTimeAsync(2_000);
      });
      await flushMicrotasks();
      // First poll still pending: still recalculating with previous data.
      expect(screen.getByText(/Recalculating/)).toBeInTheDocument();
      expect(screen.getByText('74.2 bpm')).toBeInTheDocument();

      await act(async () => {
        await vi.advanceTimersByTimeAsync(2_000);
      });
      await flushMicrotasks();
      expect(screen.getByText('88.8 bpm')).toBeInTheDocument();
      expect(screen.queryByText(/Recalculating/)).not.toBeInTheDocument();
      expect(getSessionAnalysis).toHaveBeenCalledTimes(3);
      expect(getSessionAnalysis).toHaveBeenLastCalledWith(
        'ws_001',
        expect.objectContaining({ signal: expect.any(AbortSignal) }),
      );
    } finally {
      vi.useRealTimers();
    }
  });

  it('surfaces a poll failure in the analysis error state with Retry', async () => {
    vi.useFakeTimers();
    try {
      const getSessionAnalysis = vi
        .fn()
        .mockResolvedValueOnce(analysisFixture)
        .mockRejectedValue(new Error('poll failed'));
      const analyzeSession = vi.fn().mockResolvedValue(pendingStub);
      const mockApi = createMockApi({ getSessionAnalysis, analyzeSession });
      render(<WearablesShell api={mockApi} />);
      openTab('Sessions');
      await flushMicrotasks();

      fireEvent.click(screen.getByRole('button', { name: 'Re-analyze' }));
      await flushMicrotasks();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2_000);
      });
      await flushMicrotasks();

      expect(screen.getByRole('alert')).toHaveTextContent(
        'Analysis failed for ws_001: poll failed',
      );
      expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it('stops polling a 202 re-analysis on unmount', async () => {
    vi.useFakeTimers();
    try {
      const getSessionAnalysis = vi
        .fn()
        .mockResolvedValueOnce(analysisFixture)
        .mockResolvedValue({ ...analysisFixture, pending: true, stale: true });
      const analyzeSession = vi.fn().mockResolvedValue(pendingStub);
      const mockApi = createMockApi({ getSessionAnalysis, analyzeSession });
      const { unmount } = render(<WearablesShell api={mockApi} />);
      openTab('Sessions');
      await flushMicrotasks();

      fireEvent.click(screen.getByRole('button', { name: 'Re-analyze' }));
      await flushMicrotasks();
      expect(screen.getByText(/Recalculating/)).toBeInTheDocument();
      const callsBeforeUnmount = getSessionAnalysis.mock.calls.length;

      unmount();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10_000);
      });
      await flushMicrotasks();
      expect(getSessionAnalysis).toHaveBeenCalledTimes(callsBeforeUnmount);
    } finally {
      vi.useRealTimers();
    }
  });

  it('stops polling a 202 re-analysis when the selected session changes', async () => {
    vi.useFakeTimers();
    try {
      const secondSession = {
        ...overviewFixture.sessions[0],
        id: 'ws_002',
        profile: 'gps_imu',
        started_at: '2026-12-08T16:10:00Z',
      };
      const overview: WearablesOverview = {
        ...overviewFixture,
        sessions: [overviewFixture.sessions[0], secondSession],
      };
      let ws001Calls = 0;
      const getSessionAnalysis = vi.fn((id: string) => {
        if (id === 'ws_002') {
          return Promise.resolve({ ...analysisFixture, session_id: 'ws_002', hr_bpm_est: 66.6 });
        }
        ws001Calls += 1;
        return Promise.resolve(
          ws001Calls === 1 ? analysisFixture : { ...analysisFixture, pending: true, stale: true },
        );
      });
      const analyzeSession = vi.fn().mockResolvedValue(pendingStub);
      const mockApi = createMockApi({
        getOverview: vi.fn().mockResolvedValue(overview),
        getSessionAnalysis,
        analyzeSession,
      });
      render(<WearablesShell api={mockApi} />);
      openTab('Sessions');
      await flushMicrotasks();
      expect(screen.getByText('74.2 bpm')).toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: 'Re-analyze' }));
      await flushMicrotasks();
      expect(screen.getByText(/Recalculating/)).toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: /gps_imu/i }));
      await flushMicrotasks();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10_000);
      });
      await flushMicrotasks();

      expect(screen.getByText('66.6 bpm')).toBeInTheDocument();
      const ws001PollCalls = getSessionAnalysis.mock.calls.filter(
        ([id]) => id === 'ws_001',
      ).length;
      expect(ws001PollCalls).toBe(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('does not route /wearables through CoreProvider', () => {
    const pageSource = readFileSync(`${process.cwd()}/src/app/wearables/page.tsx`, 'utf8');
    expect(pageSource).not.toMatch(/from\s+['"]@\/components\/providers\/CoreProvider['"]/);
    expect(pageSource).not.toContain('<CoreProvider');
    const shellSource = readFileSync(
      `${process.cwd()}/src/modules/wearables/components/WearablesShell.tsx`,
      'utf8',
    );
    expect(shellSource).not.toMatch(/from\s+['"]@\/components\/providers\/CoreProvider['"]/);
    expect(shellSource).not.toMatch(/from\s+['"]@\/components\/providers\/CoreProvider['"]/);
  });

  it('groups chained voice notes by chain_id ordered by part_index, newest first, with transcripts, status pills, Open Note link, and per-part playback', async () => {
    const origCreateObjectURL = URL.createObjectURL;
    const origRevokeObjectURL = URL.revokeObjectURL;
    URL.createObjectURL = vi.fn().mockReturnValue('blob:wear-audio-1');
    URL.revokeObjectURL = vi.fn();
    try {
      const fetchAudioBlob = vi.fn().mockResolvedValue(new Blob(['RIFF'], { type: 'audio/wav' }));
      const overview: WearablesOverview = {
        ...overviewFixture,
        audio_clips: voiceClipsFixture,
      };
      const mockApi = createMockApi({
        getOverview: vi.fn().mockResolvedValue(overview),
        fetchAudioBlob,
      });
      render(<WearablesShell api={mockApi} />);
      openTab('Notes');

      const voiceSection = await screen.findByLabelText('Watch voice notes');
      await waitFor(() =>
        expect(within(voiceSection).getAllByRole('article')).toHaveLength(2),
      );
      const articles = within(voiceSection).getAllByRole('article');
      // Newest chain first (wchain_test_1 at 15:02 before standalone clip at 10:00).
      expect(articles[0]).toHaveAttribute('data-testid', 'voice-chain-wchain_test_1');
      expect(articles[1]).toHaveAttribute('data-testid', 'voice-chain-wclip_test_old_fail');

      const chainCard = articles[0];
      expect(
        within(chainCard).getByText(/^\d{1,2} [A-Z][a-z]{2} · \d{2}:\d{2}$/),
      ).toBeInTheDocument();
      expect(within(chainCard).getByText(/^\d{1,2} [A-Z][a-z]{2} · \d{2}:\d{2}$/)).toBeInTheDocument();
      expect(within(chainCard).getByText('139.7s')).toBeInTheDocument();
      expect(within(chainCard).getByText('2 parts')).toBeInTheDocument();
      expect(within(chainCard).getByText('Part 1 · 120.0s · 375 KB')).toBeInTheDocument();
      expect(within(chainCard).getByText('Part 2 · 19.7s · 64 KB')).toBeInTheDocument();
      expect(within(chainCard).getByText('done')).toBeInTheDocument();
      expect(
        within(chainCard).getByText('Feeling steady after the afternoon walk.'),
      ).toBeInTheDocument();
      const noteLink = within(chainCard).getByRole('link', { name: /Open Note/ });
      expect(noteLink).toHaveAttribute('href', '/notes');

      // Parts ordered by part_index ASC (part 0 before part 1); raw clip IDs
      // stay out of visible text and live on part-row titles.
      const partRows = within(chainCard).getAllByTitle(/^wclip_test_/);
      expect(partRows.map((row) => row.getAttribute('title'))).toEqual([
        'wclip_test_1',
        'wclip_test_2',
      ]);
      expect(within(chainCard).queryByText(/wclip_test_/)).not.toBeInTheDocument();
      const partButtons = within(chainCard).getAllByRole('button', { name: 'Play WAV' });
      expect(partButtons).toHaveLength(2);
      fireEvent.click(partButtons[0]);
      await waitFor(() => expect(fetchAudioBlob).toHaveBeenCalledWith('wclip_test_1'));

      const failedCard = articles[1];
      expect(within(failedCard).getByText('failed')).toBeInTheDocument();
      expect(within(failedCard).getByText('12.4s · 40 KB')).toBeInTheDocument();
      expect(within(failedCard).getByText('STT worker timeout')).toBeInTheDocument();
      expect(within(failedCard).queryByRole('link', { name: /Open Note/ })).not.toBeInTheDocument();
    } finally {
      URL.createObjectURL = origCreateObjectURL;
      URL.revokeObjectURL = origRevokeObjectURL;
    }
  });

  it('renders body-v5 daily metrics, lights-out badge, and tags when present, and handles nulls safely', async () => {
    const mockApi = createMockApi({
      getDaily: vi.fn().mockResolvedValue(
        makeDailyResponse({
          body: {
            algorithm_version: 'body-v5',
            moderate_min: 38,
            vigorous_min: 14,
            solo_hr_bpm_median: 63.4,
            ppg_vs_pah_hr_mae_bpm: 2.3,
            daylight_min: 75,
            floors_est: 4,
            elevation_gain_m: 12.5,
            light_confirmed_sleep: true,
            tags: {
              meal: { count: 2, timestamps_utc_ms: [1765190000000, 1765210000000] },
              caffeine: { count: 1, timestamps_utc_ms: [1765180000000] },
            },
          },
        }),
      ),
    });
    render(<WearablesShell api={mockApi} />);

    expect(await screen.findByText('63.4 bpm')).toBeInTheDocument();
    expect(screen.getByText('±2.3 bpm vs PPG')).toBeInTheDocument();
    expect(screen.getByText('1h 15m')).toBeInTheDocument();
    expect(screen.getByText('4 floors · +12.5m')).toBeInTheDocument();
    expect(screen.getByText('Light-confirmed')).toBeInTheDocument();
    expect(screen.getByText('meal ×2')).toBeInTheDocument();
    expect(screen.getByText('caffeine ×1')).toBeInTheDocument();

    cleanup();

    const nullApi = createMockApi({
      getDaily: vi.fn().mockResolvedValue(
        makeDailyResponse({
          body: {
            algorithm_version: 'body-v5',
            moderate_min: 38,
            vigorous_min: 14,
            solo_hr_bpm_median: null,
            ppg_vs_pah_hr_mae_bpm: null,
            daylight_min: null,
            floors_est: null,
            elevation_gain_m: null,
            light_confirmed_sleep: false,
            tags: {},
          },
        }),
      ),
    });
    render(<WearablesShell api={nullApi} />);

    expect(await screen.findByText('Ambient lit')).toBeInTheDocument();
    const sensorSection = screen.getByLabelText('Ambient and sensor summary');
    expect(within(sensorSection).getAllByText('Not recorded')).toHaveLength(3);
    expect(within(sensorSection).queryByText('0 bpm')).not.toBeInTheDocument();
    expect(within(sensorSection).queryByText('0 floors')).not.toBeInTheDocument();
    expect(screen.queryByLabelText('Lifestyle tags')).not.toBeInTheDocument();
  });

  it('renders body-v5 session sensors, optional Tier B metrics, and human-readable marker labels', async () => {
    const mockApi = createMockApi({
      getSessionAnalysis: vi.fn().mockResolvedValue({
        ...analysisFixture,
        body_algorithm_version: 'body-v5',
        solo_hr_bpm_median: 68,
        ppg_vs_pah_hr_mae_bpm: 1.8,
        ambient_light: {
          sample_count: 14,
          min: 12,
          median: 320,
          p95: 1450,
          max: 2100,
          dark_fraction: 0.1,
          daylight_min: 18,
          dark_windows: [],
        },
        floors_est: 2,
        elevation_gain_m: 6.4,
        pressure_hpa_median: 1012.3,
        gyro_rms_rad_s: 0.42,
        gyro_p95_rad_s: 1.15,
        mag_ut_median: 44.8,
        mag_ut_std: 1.2,
        rot_active_min: 12,
        markers: [
          { t_s: 4.2, u_ms: 1765200004200, seq: 1, code: 10, label: 'meal' },
          { t_s: 19.5, u_ms: 1765200019500, seq: 2, code: 11, label: 'caffeine' },
        ],
      }),
    });
    render(<WearablesShell api={mockApi} />);
    openTab('Sessions');

    const sessionSensors = await screen.findByLabelText('Session body-v5 sensors');
    expect(within(sessionSensors).getByText('68 bpm')).toBeInTheDocument();
    expect(within(sessionSensors).getByText('±1.8 bpm vs PPG')).toBeInTheDocument();
    expect(within(sessionSensors).getByText('320 lx')).toBeInTheDocument();
    expect(within(sessionSensors).getByText('p95 1450 lx · Daylight 18m')).toBeInTheDocument();
    expect(within(sessionSensors).getByText('2 floors · +6.4m')).toBeInTheDocument();
    expect(within(sessionSensors).getByText('0.42 rad/s')).toBeInTheDocument();
    expect(within(sessionSensors).getByText('44.8 µT')).toBeInTheDocument();
    expect(within(sessionSensors).getByText('12m')).toBeInTheDocument();

    const markerTimeline = screen.getByLabelText('Session markers');
    expect(within(markerTimeline).getByText('meal @ 4.2s')).toBeInTheDocument();
    expect(within(markerTimeline).getByText('caffeine @ 19.5s')).toBeInTheDocument();

    cleanup();

    // Without Tier B fields, Tier B tiles stay hidden.
    const tierAApi = createMockApi({
      getSessionAnalysis: vi.fn().mockResolvedValue({
        ...analysisFixture,
        solo_hr_bpm_median: 68,
        gyro_rms_rad_s: null,
        mag_ut_median: null,
        rot_active_min: null,
      }),
    });
    render(<WearablesShell api={tierAApi} />);
    openTab('Sessions');
    await screen.findByLabelText('Session body-v5 sensors');
    expect(screen.queryByText('Gyro RMS')).not.toBeInTheDocument();
    expect(screen.queryByText('Magnetometer')).not.toBeInTheDocument();
    expect(screen.queryByText('Rotation Active')).not.toBeInTheDocument();
  });

  it('renders and saves body-v5 DeviceConfigPanel controls and defaults ppg_burst_include_hr to false without server spec', async () => {
    const desiredNoPpgHr = { ...desiredConfigFixture };
    delete desiredNoPpgHr.ppg_burst_include_hr;
    const cfgNoPpgHr = { ...desiredConfigFixture };
    delete cfgNoPpgHr.ppg_burst_include_hr;
    const mockApi = createMockApi({
      getDeviceConfig: vi.fn().mockResolvedValue({
        ...deviceConfigFixture,
        spec: undefined,
        config: cfgNoPpgHr,
        desired_config: desiredNoPpgHr,
      }),
      getConfigSpec: vi.fn().mockRejectedValue(new Error('no spec')),
    });
    render(<WearablesShell api={mockApi} />);
    await waitForConfigPanel();

    // PR #46 fallback default: ppg_burst_include_hr is false.
    expect(screen.getByLabelText('Include HR in PPG bursts')).not.toBeChecked();
    expect(screen.getByLabelText('Solo HR bursts enabled')).toBeChecked();
    expect(screen.getByLabelText('Solo HR burst interval (min)')).toHaveValue(5);
    expect(screen.getByLabelText('Solo HR burst duration (sec)')).toHaveValue(30);
    expect(screen.getByLabelText('Interleave solo HR after PPG')).toBeChecked();
    expect(screen.getByLabelText('Ambient light enabled')).toBeChecked();
    expect(screen.getByLabelText('Light FIFO latency (µs)')).toHaveValue(60_000_000);
    expect(screen.getByLabelText('Barometric pressure enabled')).toBeChecked();
    expect(screen.getByLabelText('Pressure period (µs)')).toHaveValue(1_000_000);
    expect(screen.getByLabelText('Pressure FIFO latency (µs)')).toHaveValue(60_000_000);
    expect(screen.getByLabelText('Motion-gated IMU enabled')).not.toBeChecked();
    expect(screen.getByLabelText('Gyroscope period (µs)')).toHaveValue(40_000);
    expect(screen.getByLabelText('Rotation vector enabled')).not.toBeChecked();
    expect(screen.getByLabelText('Magnetometer enabled')).not.toBeChecked();
    expect(
      screen.getByLabelText('5s Keep Wi-Fi On prompt after button sync'),
    ).not.toBeChecked();

    fireEvent.change(screen.getByLabelText('Solo HR burst interval (min)'), {
      target: { value: '10' },
    });
    fireEvent.click(screen.getByLabelText('Ambient light enabled'));
    fireEvent.change(screen.getByLabelText('Pressure period (µs)'), {
      target: { value: '500000' },
    });
    fireEvent.click(screen.getByLabelText('Motion-gated IMU enabled'));
    fireEvent.click(screen.getByLabelText('5s Keep Wi-Fi On prompt after button sync'));

    fireEvent.click(screen.getByRole('button', { name: 'Save device config' }));
    await waitFor(() =>
      expect(mockApi.putDeviceConfig).toHaveBeenCalledWith(
        'dev_w1',
        {
          solo_hr_burst_interval_min: 10,
          light_enabled: false,
          pressure_period_us: 500_000,
          motion_gated_imu_enabled: true,
          sync_wifi_prompt_mode: true,
        },
        { base_revision: 3 },
      ),
    );
  });

  it('keeps the config save bar non-sticky until dirty and Discard reverts edits and removes sticky state', async () => {
    const mockApi = createMockApi();
    render(<WearablesShell api={mockApi} />);
    await waitForConfigPanel();

    const saveButton = screen.getByRole('button', { name: 'Save device config' });
    const saveBar = saveButton.parentElement?.parentElement;
    expect(saveBar).not.toBeNull();
    if (!saveBar) throw new Error('config save bar not found');
    expect(saveBar).not.toHaveClass('sticky');
    expect(saveButton).toBeDisabled();
    expect(screen.queryByRole('button', { name: 'Discard' })).not.toBeInTheDocument();

    const syncInput = screen.getByLabelText('Sync interval (min)');
    expect(syncInput).toHaveValue(60);
    fireEvent.change(syncInput, { target: { value: '30' } });

    await waitFor(() => expect(saveBar).toHaveClass('sticky'));
    expect(saveButton).toBeEnabled();
    const discard = screen.getByRole('button', { name: 'Discard' });
    fireEvent.click(discard);

    await waitFor(() => expect(syncInput).toHaveValue(60));
    expect(saveBar).not.toHaveClass('sticky');
    expect(screen.queryByRole('button', { name: 'Discard' })).not.toBeInTheDocument();
    expect(saveButton).toBeDisabled();
  });

  it('hides empty abandoned session stubs by default and reveals them with the empty toggle', async () => {
    const emptyStub = {
      ...overviewFixture.sessions[0],
      id: 'ws_stub_empty',
      profile: 'imu_hr',
      status: 'abandoned',
      started_at: '2026-12-08T15:20:00Z',
      ended_at: '2026-12-08T15:20:45Z',
      analytics: {
        ...overviewFixture.sessions[0].analytics!,
        session_id: 'ws_stub_empty',
        steps_delta: 0,
        hr_bpm_est: null,
      },
    };
    const overview: WearablesOverview = {
      ...overviewFixture,
      sessions: [overviewFixture.sessions[0], emptyStub],
    };
    const mockApi = createMockApi({ getOverview: vi.fn().mockResolvedValue(overview) });
    render(<WearablesShell api={mockApi} />);
    openTab('Sessions');

    expect(
      await screen.findByRole('button', { name: /multimodal_exp/i }),
    ).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /imu_hr/i })).not.toBeInTheDocument();
    expect(screen.getByText('Captured Sessions (2)')).toBeInTheDocument();

    const hideEmpty = screen.getByRole('button', { name: 'Hide empty (1)' });
    expect(hideEmpty).toHaveAttribute('aria-pressed', 'true');
    fireEvent.click(hideEmpty);

    expect(await screen.findByRole('button', { name: /imu_hr/i })).toBeInTheDocument();
    const showEmpty = screen.getByRole('button', { name: 'Show empty (1)' });
    expect(showEmpty).toHaveAttribute('aria-pressed', 'false');
    expect(screen.queryByRole('button', { name: 'Hide empty (1)' })).not.toBeInTheDocument();
  });

  it('scrolls the session detail card with a sticky-tab scroll margin and honors reduced motion', async () => {
    const originalMatchMedia = window.matchMedia;
    const originalScrollIntoView = Element.prototype.scrollIntoView;
    const scrollIntoView = vi.fn();
    const matchMedia = vi.fn((query: string) => ({
      matches: query === '(max-width: 1023px)' || query === '(prefers-reduced-motion: reduce)',
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }));
    try {
      Object.defineProperty(window, 'matchMedia', {
        configurable: true,
        writable: true,
        value: matchMedia,
      });
      Element.prototype.scrollIntoView = scrollIntoView;

      const mockApi = createMockApi();
      render(<WearablesShell api={mockApi} />);
      openTab('Sessions');

      const heading = await screen.findByRole('heading', {
        name: 'Session Signal Analytics',
      });
      const detailCard = heading.closest('.card');
      expect(detailCard).not.toBeNull();
      expect(detailCard).toHaveClass(
        'scroll-mt-[calc(env(safe-area-inset-top,0px)+4.5rem)]',
      );

      fireEvent.click(screen.getByRole('button', { name: /multimodal_exp/i }));
      expect(scrollIntoView).toHaveBeenCalledWith({ behavior: 'auto', block: 'start' });
    } finally {
      window.matchMedia = originalMatchMedia;
      Element.prototype.scrollIntoView = originalScrollIntoView;
    }
  });

  it('mounts the audio player inside the active voice chain card when Play WAV is clicked', async () => {
    const origCreateObjectURL = URL.createObjectURL;
    const origRevokeObjectURL = URL.revokeObjectURL;
    URL.createObjectURL = vi.fn().mockReturnValue('blob:wear-audio-active');
    URL.revokeObjectURL = vi.fn();
    try {
      const fetchAudioBlob = vi
        .fn()
        .mockResolvedValue(new Blob(['RIFF'], { type: 'audio/wav' }));
      const overview: WearablesOverview = {
        ...overviewFixture,
        audio_clips: voiceClipsFixture,
      };
      const mockApi = createMockApi({
        getOverview: vi.fn().mockResolvedValue(overview),
        fetchAudioBlob,
      });
      render(<WearablesShell api={mockApi} />);
      openTab('Notes');

      const chainCard = await screen.findByTestId('voice-chain-wchain_test_1');
      const failedCard = screen.getByTestId('voice-chain-wclip_test_old_fail');
      expect(chainCard.querySelector('audio')).toBeNull();

      const partButtons = within(chainCard).getAllByRole('button', { name: 'Play WAV' });
      fireEvent.click(partButtons[1]);
      await waitFor(() => expect(fetchAudioBlob).toHaveBeenCalledWith('wclip_test_2'));

      await waitFor(() => {
        const audio = chainCard.querySelector('audio');
        expect(audio).not.toBeNull();
        expect(audio).toHaveAttribute('src', 'blob:wear-audio-active');
      });
      expect(chainCard.querySelector('audio')?.closest('article')).toBe(chainCard);
      expect(failedCard.querySelector('audio')).toBeNull();
    } finally {
      URL.createObjectURL = origCreateObjectURL;
      URL.revokeObjectURL = origRevokeObjectURL;
    }
  });

  it('clears voice note playback and revokes its object URL when leaving Notes, so returning does not autoplay', async () => {
    const origCreateObjectURL = URL.createObjectURL;
    const origRevokeObjectURL = URL.revokeObjectURL;
    const createObjectURL = vi.fn().mockReturnValue('blob:wear-audio-cleanup');
    const revokeObjectURL = vi.fn();
    URL.createObjectURL = createObjectURL;
    URL.revokeObjectURL = revokeObjectURL;
    try {
      const fetchAudioBlob = vi
        .fn()
        .mockResolvedValue(new Blob(['RIFF'], { type: 'audio/wav' }));
      const overview: WearablesOverview = {
        ...overviewFixture,
        audio_clips: voiceClipsFixture,
      };
      const mockApi = createMockApi({
        getOverview: vi.fn().mockResolvedValue(overview),
        fetchAudioBlob,
      });
      render(<WearablesShell api={mockApi} />);
      openTab('Notes');

      const chainCard = await screen.findByTestId('voice-chain-wchain_test_1');
      fireEvent.click(within(chainCard).getAllByRole('button', { name: 'Play WAV' })[0]);
      await waitFor(() =>
        expect(chainCard.querySelector('audio')).toHaveAttribute('src', 'blob:wear-audio-cleanup'),
      );
      expect(createObjectURL).toHaveBeenCalledTimes(1);

      openTab('Today');
      expect(document.querySelector('audio')).toBeNull();
      expect(revokeObjectURL).toHaveBeenCalledWith('blob:wear-audio-cleanup');

      openTab('Notes');
      const returnedCard = await screen.findByTestId('voice-chain-wchain_test_1');
      expect(returnedCard.querySelector('audio')).toBeNull();
      expect(createObjectURL).toHaveBeenCalledTimes(1);

      // Play WAV still works after returning to Notes.
      fireEvent.click(within(returnedCard).getAllByRole('button', { name: 'Play WAV' })[0]);
      await waitFor(() =>
        expect(returnedCard.querySelector('audio')).toHaveAttribute('src', 'blob:wear-audio-cleanup'),
      );
      expect(createObjectURL).toHaveBeenCalledTimes(2);
    } finally {
      URL.createObjectURL = origCreateObjectURL;
      URL.revokeObjectURL = origRevokeObjectURL;
    }
  });

  it('clears voice note playback and revokes its object URL on popstate when Back leaves Notes', async () => {
    const origCreateObjectURL = URL.createObjectURL;
    const origRevokeObjectURL = URL.revokeObjectURL;
    const createObjectURL = vi.fn().mockReturnValue('blob:wear-audio-popstate');
    const revokeObjectURL = vi.fn();
    URL.createObjectURL = createObjectURL;
    URL.revokeObjectURL = revokeObjectURL;
    try {
      const fetchAudioBlob = vi
        .fn()
        .mockResolvedValue(new Blob(['RIFF'], { type: 'audio/wav' }));
      const overview: WearablesOverview = {
        ...overviewFixture,
        audio_clips: voiceClipsFixture,
      };
      const mockApi = createMockApi({
        getOverview: vi.fn().mockResolvedValue(overview),
        fetchAudioBlob,
      });
      render(<WearablesShell api={mockApi} />);
      openTab('Notes');

      const chainCard = await screen.findByTestId('voice-chain-wchain_test_1');
      fireEvent.click(within(chainCard).getAllByRole('button', { name: 'Play WAV' })[0]);
      await waitFor(() =>
        expect(chainCard.querySelector('audio')).toHaveAttribute('src', 'blob:wear-audio-popstate'),
      );

      window.history.replaceState(null, '', '/wearables?tab=today');
      fireEvent(window, new Event('popstate'));
      expect(await screen.findByRole('tab', { name: /^Today/ })).toHaveAttribute(
        'aria-selected',
        'true',
      );
      expect(document.querySelector('audio')).toBeNull();
      expect(revokeObjectURL).toHaveBeenCalledWith('blob:wear-audio-popstate');

      window.history.replaceState(null, '', '/wearables?tab=notes');
      fireEvent(window, new Event('popstate'));
      const returnedCard = await screen.findByTestId('voice-chain-wchain_test_1');
      expect(returnedCard.querySelector('audio')).toBeNull();
      expect(createObjectURL).toHaveBeenCalledTimes(1);
    } finally {
      URL.createObjectURL = origCreateObjectURL;
      URL.revokeObjectURL = origRevokeObjectURL;
    }
  });

  it('does not attach an object URL or autoplay when a voice clip fetch resolves after leaving Notes', async () => {
    const origCreateObjectURL = URL.createObjectURL;
    const origRevokeObjectURL = URL.revokeObjectURL;
    const createObjectURL = vi.fn().mockReturnValue('blob:wear-audio-late');
    const revokeObjectURL = vi.fn();
    URL.createObjectURL = createObjectURL;
    URL.revokeObjectURL = revokeObjectURL;
    let resolveBlob!: (blob: Blob) => void;
    const fetchAudioBlob = vi.fn(
      () =>
        new Promise<Blob>((resolve) => {
          resolveBlob = resolve;
        }),
    );
    try {
      const overview: WearablesOverview = {
        ...overviewFixture,
        audio_clips: voiceClipsFixture,
      };
      const mockApi = createMockApi({
        getOverview: vi.fn().mockResolvedValue(overview),
        fetchAudioBlob,
      });
      render(<WearablesShell api={mockApi} />);
      openTab('Notes');

      const chainCard = await screen.findByTestId('voice-chain-wchain_test_1');
      fireEvent.click(within(chainCard).getAllByRole('button', { name: 'Play WAV' })[0]);
      expect(fetchAudioBlob).toHaveBeenCalledWith('wclip_test_1');

      // Leave Notes before the audio request settles, then resolve it.
      openTab('Watch');
      await act(async () => {
        resolveBlob(new Blob(['RIFF'], { type: 'audio/wav' }));
      });
      await flushMicrotasks();

      expect(createObjectURL).not.toHaveBeenCalled();
      expect(document.querySelector('audio')).toBeNull();

      openTab('Notes');
      const returnedCard = await screen.findByTestId('voice-chain-wchain_test_1');
      expect(returnedCard.querySelector('audio')).toBeNull();
      expect(createObjectURL).not.toHaveBeenCalled();
    } finally {
      URL.createObjectURL = origCreateObjectURL;
      URL.revokeObjectURL = origRevokeObjectURL;
    }
  });
});

describe('WearablesChart', () => {
  afterEach(() => {
    cleanup();
    resetUrl();
  });

  it('falls back to the first tab with data when the selected tab is empty for the next session', () => {
    const first: WearableSessionAnalysis = {
      ...analysisFixture,
      session_id: 'ws_a',
      series: {
        ...analysisFixture.series,
        ppg_filtered: [
          [0, 1],
          [1, 2],
        ],
        hr_bpm: [],
      },
    };
    const second: WearableSessionAnalysis = {
      ...analysisFixture,
      session_id: 'ws_b',
      series: {
        ...analysisFixture.series,
        ppg_filtered: [],
        hr_bpm: [
          [0, 70],
          [1, 71],
        ],
      },
    };

    const { rerender } = render(<WearablesChart analysis={first} />);
    expect(screen.getByRole('tab', { name: /Filtered Optical PPG/ })).toHaveClass('bg-potato-500');

    rerender(<WearablesChart analysis={second} />);
    expect(screen.getByRole('tab', { name: /Hardware HR/ })).toHaveClass('bg-potato-500');
    expect(screen.getByRole('tab', { name: /Filtered Optical PPG/ })).not.toHaveClass(
      'bg-potato-500',
    );
  });

  it('renders its empty state instead of crashing when series is missing', () => {
    const missingSeries = {
      ...analysisFixture,
      series: undefined,
    } as unknown as WearableSessionAnalysis;
    expect(() => render(<WearablesChart analysis={missingSeries} />)).not.toThrow();
    expect(screen.getByText(/Fewer than 2 points recorded/)).toBeInTheDocument();
  });

  it('renders its empty state instead of crashing on a pending stub payload', () => {
    const stubPayload = {
      session_id: 'ws_001',
      status: 'pending',
      pending: true,
      stale: true,
    } as unknown as WearableSessionAnalysis;
    expect(() => render(<WearablesChart analysis={stubPayload} />)).not.toThrow();
    expect(screen.getByText(/Fewer than 2 points recorded/)).toBeInTheDocument();
  });

  it('exposes tablist semantics, a labelled region, and a visually-hidden data summary', () => {
    render(<WearablesChart analysis={analysisFixture} />);

    expect(screen.getByRole('tablist', { name: 'Signal series' })).toBeInTheDocument();
    // P0 overhaul: tabs are reordered HR -> Motion -> Pressure -> PPG.
    // The fixture only has >=2 PPG points, so PPG stays the active fallback
    // even though it is now last in DOM order.
    const tabLabels = screen.getAllByRole('tab').map((t) => t.textContent ?? '');
    expect(tabLabels[0]).toMatch(/Hardware HR/);
    expect(tabLabels[1]).toMatch(/Accel Magnitude/);
    expect(tabLabels[2]).toMatch(/Barometric Pressure/);
    expect(tabLabels[3]).toMatch(/Filtered Optical PPG/);
    const activeTab = screen.getByRole('tab', { name: /Filtered Optical PPG/ });
    expect(activeTab).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('tab', { name: /Hardware HR/ })).toHaveAttribute(
      'aria-selected',
      'false',
    );
    expect(
      screen.getByRole('region', {
        name: /Session signal chart: Filtered Optical PPG/,
      }),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Filtered Optical PPG: 2 points, 0\.0s to 0\.0s, minimum 100\.0 adc, maximum 120\.0 adc/),
    ).toHaveClass('sr-only');
  });
});
