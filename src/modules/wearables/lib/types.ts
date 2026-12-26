export interface WearableDeviceInfo {
  id: string;
  name: string | null;
  last_seen: string | null;
  created_at: string;
}

export interface WearableInventoryRecord {
  device_id: string;
  updated_at: string;
  inventory: {
    os_sdk?: number;
    os_release?: string;
    app_version?: string;
    sensor_count?: number;
    battery?: { pct?: number; temp_tenths_c?: number; voltage_mv?: number };
    data_avail_bytes?: number;
    ram_avail_bytes?: number;
    vibrator?: { has_vibrator?: boolean; has_amplitude_control?: boolean };
    sensors?: Array<{
      type: number;
      name: string;
      vendor: string;
      string_type: string;
      min_delay_us: number;
      fifo_max_event_count: number;
      is_ppg_candidate?: boolean;
      is_heart_rate?: boolean;
    }>;
  };
}

export interface WearableSessionAnalyticsSummary {
  session_id: string;
  computed_at: string;
  hr_bpm_est: number | null;
  hrv_rmssd_ms: number | null;
  hrv_sdnn_ms: number | null;
  ibi_count: number;
  ppg_sqi: number | null;
  motion_rms: number | null;
  gps_distance_m: number | null;
  steps_delta: number | null;
  marker_count: number;
  // Present on the analysis payload; the overview only guarantees
  // chunk_count (see WearableAnalyticsRepo.list_for_user on the server).
  chunk_count?: number | null;
  chunk_fingerprint?: string | null;
  chunks_used?: number;
  chunks_missing?: number;
  chunks_failed?: number;
  ibi_count_raw?: number;
  ppg_bursts?: number;
  ppg_bursts_analyzed?: number;
  ppg_nonfinite_samples?: number;
}

export interface WearableSession {
  id: string;
  device_id: string;
  device_pseudonym: string;
  profile: string;
  status: string;
  started_at: string;
  ended_at: string | null;
  tz_offset_min: number;
  streams: string[];
  observed: Record<string, unknown>;
  battery_start: number | null;
  battery_end: number | null;
  analytics?: WearableSessionAnalyticsSummary | null;
}

export interface WearableMarker {
  t_s: number;
  u_ms: number;
  seq: number;
  code: number;
  label?: string;
}

export interface WearableSoloHrBurst {
  start_utc_ms: number;
  end_utc_ms: number;
  count: number;
  median_bpm: number;
  min_bpm: number;
  max_bpm: number;
}

export interface WearableDarkWindow {
  start_utc_ms: number;
  end_utc_ms: number;
  duration_min: number;
}

export interface WearableAmbientLightSummary {
  sample_count: number;
  min: number | null;
  median: number | null;
  p95: number | null;
  max: number | null;
  dark_fraction: number | null;
  daylight_min: number | null;
  dark_windows: WearableDarkWindow[];
}

export interface WearableSessionAnalysis extends WearableSessionAnalyticsSummary {
  chunk_count?: number;
  ppg_bursts?: number;
  /** Server cache flags on GET /analysis and POST /analyze (200) responses. */
  pending?: boolean;
  stale?: boolean;
  hw_hr_median_bpm: number | null;
  stream_counts: Record<string, number>;
  markers?: WearableMarker[];
  /** Body-v5 session sensor fields (solo HR, ambient light, barometer, Tier B IMU). */
  solo_hr_count?: number;
  solo_hr_sample_count?: number;
  solo_hr_bpm_median?: number | null;
  solo_hr_bpm_min?: number | null;
  solo_hr_bpm_max?: number | null;
  solo_hr?: WearableSoloHrBurst[];
  ppg_vs_pah_hr_mae_bpm?: number | null;
  ambient_light?: WearableAmbientLightSummary | null;
  daylight_min?: number | null;
  pressure_hpa_median?: number | null;
  elevation_gain_m?: number | null;
  elevation_loss_m?: number | null;
  floors_est?: number | null;
  gyro_sample_count?: number;
  gyro_duration_s?: number | null;
  gyro_rms_rad_s?: number | null;
  gyro_p95_rad_s?: number | null;
  mag_sample_count?: number;
  mag_duration_s?: number | null;
  mag_ut_median?: number | null;
  mag_ut_std?: number | null;
  rot_sample_count?: number;
  rot_duration_s?: number | null;
  rot_active_min?: number | null;
  body_algorithm_version?: string | null;
  /** Optional nightly/body aggregates when the server includes them. */
  body?: Record<string, unknown> | null;
  body_by_date?: Record<string, Record<string, unknown>> | null;
  series: {
    ppg_filtered: Array<[number, number]>;
    hr_bpm: Array<[number, number]>;
    acc_mag: Array<[number, number]>;
    pressure: Array<[number, number]>;
    markers: WearableMarker[];
    location: Array<[number, number]>;
  };
}

/**
 * 202 stub from POST `/v1/wearables/sessions/{id}/analyze` when a compute is
 * needed: the server runs the analysis on a background thread (async
 * single-flight) and the client must poll GET `/analysis` until it clears.
 * This shape has no `series`/metrics — never store it as an analysis.
 */
export interface WearableAnalysisPending {
  session_id: string;
  status: 'pending';
  pending: true;
  stale: boolean;
}

/** Result of POST `/analyze`: a full 200 analysis or a 202 pending stub. */
export type AnalyzeResult = WearableSessionAnalysis | WearableAnalysisPending;

export interface WearableCommand {
  id: string;
  device_id: string;
  sequence: number;
  action: 'haptic_pattern' | 'show_prompt' | 'dismiss_prompt' | 'stop_session' | 'set_config';
  parameters: Record<string, unknown>;
  issued_at: string;
  expires_at: string;
  status: 'pending' | 'acked' | 'rejected' | 'expired';
  result: Record<string, unknown> | null;
  acked_at: string | null;
}

export interface WearableAudioClip {
  id: string;
  device_id: string;
  session_id: string | null;
  duration_ms: number;
  sample_rate: number;
  byte_size: number;
  sha256: string;
  created_at: string;
  chain_id?: string | null;
  part_index?: number;
  is_final?: boolean;
  captured_utc_ms?: number | null;
  clock_source?: string | null;
  transcript_text?: string | null;
  transcript_status?: 'pending' | 'processing' | 'done' | 'failed' | string;
  transcript_attempts?: number;
  transcript_error?: string | null;
  transcribed_at?: string | null;
  note_id?: string | null;
}

/** One server-spec entry describing a single config key (bounds + default). */
export interface WearableConfigKeySpec {
  type: string;
  default: unknown;
  scope: string;
  min_version_code: number;
  minimum: number | null;
  maximum: number | null;
  choices: string[] | null;
  radio_interval: boolean;
}

export interface WearableConfigSpecResponse {
  config_schema: number;
  min_app_version_code: number;
  spec: Record<string, WearableConfigKeySpec>;
}

/**
 * Desired-vs-applied envelope from GET/PUT
 * `/v1/wearables/devices/{device_id}/config`.
 * `config` is the capture-scope config filtered for the device build;
 * `desired_config` is the full merged desired snapshot.
 */
export interface WearableDeviceConfig {
  device_id: string;
  user_id?: string;
  config_revision: number;
  desired_revision: number;
  applied_revision: number | null;
  config_schema: number;
  desired_schema?: number;
  config_sha256?: string;
  min_app_version_code?: number;
  app_version_code?: number | null;
  config: Record<string, unknown>;
  desired_config: Record<string, unknown>;
  overrides?: Record<string, unknown>;
  unsupported_keys: string[];
  ack_status: string;
  applied_config: Record<string, unknown> | null;
  ack_detail: Record<string, unknown> | null;
  last_ack_at: string | null;
  updated_at: string;
  updated_by: string | null;
  spec?: Record<string, WearableConfigKeySpec>;
  legacy_wake_hint_enqueued?: boolean;
  legacy_command_id?: string | null;
}

/** Compact per-device config status carried on the overview payload. */
export interface WearableDeviceConfigStatus {
  device_id: string;
  desired_revision: number;
  applied_revision: number | null;
  ack_status: string;
  updated_at: string;
  last_ack_at: string | null;
}

export interface WearableConfigHistoryEntry {
  id: string;
  user_id?: string;
  device_id: string;
  revision: number;
  config: Record<string, unknown>;
  changed_keys: string[];
  source: string;
  note: string | null;
  created_at: string;
}

export interface WearableConfigHistoryResponse {
  device_id: string;
  history: WearableConfigHistoryEntry[];
}

export type WearableConfigOverrides = Record<string, unknown>;

export interface PutDeviceConfigOptions {
  base_revision?: number;
  note?: string;
  force_aggressive?: boolean;
}

/**
 * One per-day rollup row from GET `/v1/wearables/daily`.
 *
 * Field names mirror the server `WearableDailyRollupRepo` columns exactly
 * (plus the API's `date` alias for `local_date` and the parsed `body`
 * object for `body_json`). Every metric is nullable: aggregates below the
 * coverage/quality gates are stored as null, never 0, and the dashboard
 * must render nulls as "Not recorded" rather than a numeric zero.
 * `body.vigorous_min` / `body.moderate_min` live inside `body`, while
 * `light_min` / `sedentary_min` / `activity_min` are top-level columns.
 */
export interface WearableDailyRollup {
  date: string;
  local_date?: string;
  tz_name?: string | null;
  device_ids?: string[];
  session_count?: number | null;
  chunk_count?: number | null;
  steps_delta: number | null;
  active_min: number | null;
  worn_min: number | null;
  hr_mean?: number | null;
  hr_median?: number | null;
  hw_hr_n?: number | null;
  ppg_burst_n?: number | null;
  hrv_rmssd_ms: number | null;
  hrv_sdnn_ms?: number | null;
  coverage_pct: number | null;
  sleep_tst_min: number | null;
  sleep_spt_min?: number | null;
  sleep_efficiency: number | null;
  waso_min: number | null;
  awakenings: number | null;
  sleep_onset_local: string | null;
  sleep_wake_local: string | null;
  sleep_midpoint_local?: string | null;
  sleep_validity: string | null;
  activity_min: number | null;
  sedentary_min: number | null;
  light_min: number | null;
  resting_hr_bpm: number | null;
  resting_hr_n: number | null;
  quality_tier: string | null;
  algorithm_version?: string | null;
  computed_at?: string | null;
  gps_distance_m?: number | null;
  ppg_valid_sec?: number | null;
  ppg_sqi_mean?: number | null;
  ppg_sqi_min?: number | null;
  motion_rms_pooled?: number | null;
  body?: {
    algorithm_version?: string | null;
    moderate_min?: number | null;
    vigorous_min?: number | null;
    mvpa_bout_min?: number | null;
    sedentary_bout_min?: number | null;
    /** Longest sedentary bout in the server `body` extras (rollups.py). */
    sedentary_longest_bout_min?: number | null;
    /** Median cadence in steps/min in the server `body` extras. */
    cadence_steps_min?: number | null;
    steps_reboot_resets?: number | null;
    nightly_rmssd_ms?: number | null;
    /** Nightly-log RMSSD (log scale, NOT ms; separate from pooled hrv_rmssd_ms). */
    nightly_log_rmssd?: number | null;
    nightly_n?: number | null;
    sleep_reason?: string | null;
    sleep_wear_fraction?: number | null;
    sleep_acc_coverage?: number | null;
    light_confirmed_sleep?: boolean | null;
    lights_out_utc_ms?: number | null;
    lights_on_utc_ms?: number | null;
    daylight_min?: number | null;
    dark_windows?: WearableDarkWindow[] | null;
    floors_est?: number | null;
    elevation_gain_m?: number | null;
    elevation_loss_m?: number | null;
    pressure_hpa_median?: number | null;
    solo_hr_bpm_median?: number | null;
    solo_hr_sample_count?: number | null;
    solo_hr_bpm_min?: number | null;
    solo_hr_bpm_max?: number | null;
    ppg_vs_pah_hr_mae_bpm?: number | null;
    tags?: Record<string, { count: number; timestamps_utc_ms: number[] }> | null;
    quality_tier?: string | null;
    [key: string]: unknown;
  };
}

export interface WearableDailyResponse {
  from_date: string;
  to_date: string;
  tz: string | null;
  days: WearableDailyRollup[];
}

/** Metrics the server `/trends` endpoint accepts (TrendMetric literal). */
export type WearableTrendMetric =
  | 'hrv_rmssd_ms'
  | 'steps_delta'
  | 'hr_mean'
  | 'sleep_tst_min'
  | 'resting_hr_bpm'
  | 'activity_min';

export interface WearableTrendPoint {
  date: string;
  value: number | null;
}

export interface WearableTrendResponse {
  metric: string;
  from_date: string;
  to_date: string;
  tz: string | null;
  weeks: number;
  days: WearableTrendPoint[];
  series?: WearableTrendPoint[];
}

/** Streams the server `/series` endpoint accepts (SeriesStream literal). */
export type WearableSeriesStream = 'hr_bpm' | 'ppg_filtered' | 'acc_mag';

export interface WearableSeriesPoint {
  /** Bucket start, epoch seconds. */
  t: number;
  /** Bucket start, epoch milliseconds. */
  t_ms: number;
  value: number;
}

export interface WearableSeriesResponse {
  stream: string;
  from: string;
  to: string;
  bucket_s: number;
  points: WearableSeriesPoint[];
  series?: WearableSeriesPoint[];
}

export interface WearablesOverview {
  devices: WearableDeviceInfo[];
  device_configs?: WearableDeviceConfigStatus[];
  inventories: WearableInventoryRecord[];
  sessions: WearableSession[];
  commands: WearableCommand[];
  audio_clips: WearableAudioClip[];
}
