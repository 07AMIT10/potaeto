# Wearables — Design

## Architecture

```
Wear OS app (apps/wear)                  Core (apps/orchestrator)
 CollectionService → NDJSON chunks  ───>  /v1/wearables (api.py)
 WatchConfig apply/clamp, TokenVault <──  WearablesStore + SQLite repos
 UploadWorker, CommandPollWorker          processing/body/rollups/audio
 voice notes, haptics, watch face         dashboard, tools, nightly job
```

- `module.py` mounts the `/v1/wearables` router, the ASGI JSON body-cap
  middleware, tools, runtime hooks, and `depends_on=("memory", "notes", "voice")`.
- `runtime.py` resolves the chunk dir (`POTAETO_WEARABLES_DIR`, else next to
  the DB, else a temp scratch dir for `:memory:` DBs), builds `WearablesStore`,
  seeds/disables the nightly rollup job, and runs a 15 s audio-transcription
  recovery drain for file-backed DBs.
- `api.py` owns request validation, rate limits, body caps, and error mapping;
  `repo.py` is the only writer for wearable tables. `processing.py` is the
  streaming DSP core, `body.py` the body-analytics v5 model, `rollups.py`
  merges bursts into daily rollups and runs async analysis, `audio_notes.py`
  handles Whisper/Notes materialization, `jobs.py` the nightly job, and
  `tools.py` capped read-only tools.

## Data model (baseline migrations `0025`–`0034`)

The schema lives in the frozen baseline migration chain, not a module-owned
migration directory. Any *new* wearable schema change must add a new file under
`apps/orchestrator/app/modules/wearables/migrations/NNNN_*.sql`.

| Migration | Tables / change |
|---|---|
| `0025_wearables.sql` | `wearable_sessions` (manifest, status `recording/completed/abandoned`, anchor pair, streams/observed JSON, battery); `wearable_chunks` (receipts, unique `(session_id, stream, sequence)`, rel path, SHA, counts, time bounds); `wearable_inventories`; `wearable_commands` (sequence, allow-listed action, TTL/status/result). |
| `0026_wearables_analytics.sql` | `wearable_session_analytics` (cached session DSP columns + `summary_json`); `wearable_audio_clips`. |
| `0027_wearable_commands_set_config.sql` | Rebuilds `wearable_commands` to extend the action CHECK with `set_config`. |
| `0028_wearable_device_configs.sql` | `wearable_device_configs` (desired revision/schema, overrides/desired config, ack status/applied revision, min version); `wearable_config_history` (full snapshots, source `seed/api/rollback/system`, unique `(device_id, revision)`). |
| `0029_wearable_rollups.sql` | `wearable_analysis_pending` (single-flight marker); `wearable_burst_rollups` (per-burst metrics, `merge_json` sums, quality/pipeline version); `wearable_daily_rollups` (per-user/local-date/tz aggregates). |
| `0030_body_analytics.sql` | Rebuilds `wearable_daily_rollups` with sleep/activity/resting-HR/body columns (`sleep_*`, `waso_min`, `activity_min`, `sedentary_min`, `light_min`, `resting_hr_bpm`, `quality_tier`, `algorithm_version`, `body_json`). |
| `0034_wearable_audio_notes.sql` | Rebuilds `wearable_audio_clips` with `chain_id`/`part_index`/`is_final`, capture clock fields, transcript status/attempts/error, and `note_id`; marks legacy clips `done`. |

- **Storage:** immutable compressed chunks live under
  `<wearables_dir>/<sha256(user_id)[:16]>/<session_id>/<stream>/<chunk_id>.ndjson.gz`
  (mode `0600`, atomic temp-file replace); audio clips live under the same
  user bucket in `audio/<clip_id>.wav` with `RIFF/WAVE` + SHA-256 verification.
  Raw sample payloads never enter SQLite.

## Capture and ingest flow

1. **Pairing:** a paired device bearer token authenticates every `/v1/wearables`
   call via `require_device`; `POST /pair-code` mints a 5-minute one-time code.
   `TokenVault` stores the watch token with Android Keystore AES/GCM.
2. **Session manifest:** `POST /sessions` stores device pseudonym, app/firmware
   versions, profile, streams, manifest/observed JSON, anchor (`anchor_utc_ms`,
   `anchor_elapsed_ns`), and battery bounds. Identical replays return `200`;
   conflicting replays return `409`. Client IDs must match the safe ID pattern.
3. **Chunks:** `PUT /sessions/{id}/chunks/{chunk_id}` verifies headers and body:
   bounded gzip decompression (`8 MiB` compressed, `64 MiB` uncompressed by
   default), SHA-256 match, NDJSON schema v1 per line (`v=1`, expected `s`,
   numeric finite `x` vector, integer `t/a/q/u`), and exact sample count. Each
   line preserves the full sensor vector plus monotonic/UTC timing.
   - Idempotency is keyed by `(session_id, chunk_id)` and
     `(session_id, stream, sequence)`.
   - A `completed`/`abandoned` session is sealed: new chunks get `409`, while an
     exact replay of an existing chunk still returns `200 duplicate`.
4. **Completion:** `POST /sessions/{id}/complete` validates the manifest, seals
   the session, and returns immediately; if the cached analysis fingerprint
   (chunk receipts + files) is missing or stale it schedules a background
   recompute. `GET /sessions/{id}` returns metadata and receipts, never paths.
5. **Commands:** `POST /commands` queues allow-listed actions with monotonic
   per-device sequence and TTL (5–300 s, default 60). `GET /commands?after=`
   returns only unexpired pending commands; the watch acks via
   `POST /commands/{id}/ack` (`accepted` + result). History routes mark overdue
   pending commands expired instead of pretending they are deliverable.

Body caps: `WearablesJsonBodyCapMiddleware` rejects non-upload `/v1/wearables`
bodies over 1 MiB with `413`; free-form inventory/manifest fields are capped at
256 KiB. Upload routes stream with incremental caps so a missing or dishonest
`Content-Length` cannot bypass the limit.

## Analytics and rollups

- **Session streaming DSP (`processing.py`):** iterates chunk lines without
  retaining raw streams, isolates corrupt/missing chunks, drops non-finite
  samples, and computes HR estimate, HRV (RMSSD/SDNN with minimum IBI and
  correction gates), PPG SQI, motion RMS, steps delta (reboot-reset aware), GPS
  distance, markers, ambient light, pressure/elevation, solo-HR cross-checks,
  and tier-B IMU summaries. `chunk_fingerprint` keys cached analytics.
- **Async analysis (`rollups.py`):** `POST /analyze` returns `202 pending` when
  compute is needed and runs one background compute per session (in-process
  lock + `wearable_analysis_pending` marker, reclaimable after 600 s). `GET
  /analysis` returns fresh cache; a stale cache is returned immediately with
  `stale: true, pending: true` while recomputing; only a first-ever compute is
  synchronous. Rate limits: analyze 10/min, complete 10/min, analysis GET and
  `/series` share 30/min per device.
- **Burst rollups:** each PPG burst stores merge sums (`sum_ibi`,
  `sum_succ_diff2`, `succ_n`, `sum_ibi2`) and quality tier. Pooled HRV computes
  `RMSSD = sqrt(Σsucc²/Σn)` and sample SDNN from sums; non-`pass` tiers and
  stationary-high-HR artifacts are excluded, and legacy rows without a tier are
  treated as pass. Successive differences never span bursts.
- **Daily rollups (`0029`/`0030`):** local-date rows use fixed session offsets
  (`UTC+HH:MM`); sleep is attributed to the wake local date (noon-to-noon) and
  contiguous non-overlapping sleep fragments split by reboots are stitched
  when gaps are ≤ 30 min. Body v5 computes ENMO epochs, HDCZA-style sleep/wake
  with wear gates (`off-wrist`/charging can never score as sleep), activity
  minutes/bouts, resting HR from pass-tier bursts overlapping low activity, and
  gated HRV. Metrics carry coverage/quality/algorithm version; low-coverage
  aggregates stay null. No sleep staging or clinical claims.
- **Nightly job (`jobs.py`):** `wearables.daily.v1`, cron `20 0 * * *` in
  `user_tz`, runs the single internal `wearables_rollup` tool:
  `recompute_dirty_days` then, when `wearables_daily_enabled` is on, upserts one
  episodic memory per daily row (`source="wearables_daily"`,
  `source_ref=user:date:tz`) via `MemoryService`. Seeding requires both
  `wearables_daily_enabled` and `scheduler_enabled`; existing enabled jobs are
  preserved, and turning the flag off disables only the seeded job.

## Desired-state config and guardrails

`config.py` is the single validator (`CONFIG_SPEC`, `CONFIG_SCHEMA=1`). Each key
declares type, default, scope (`capture` sent to watch; `server` stays server),
bounds, and `min_version_code`. Capture scope covers profile, radio/sync
intervals, PPG bursts/raw/solo HR, IMU/step/light/pressure streams, wrist
gating, storage/battery thresholds, chunk duration, and location. Server scope
holds analysis toggles, `retention_days` (currently config metadata only), and
`timezone`.

Hard guardrails (`ConfigGuardrailError` → HTTP `422`):
- radio intervals are `0` (manual) or `15..180` minutes;
- PPG burst duty cycle ≤ 10%;
- accelerometer/step/pressure FIFO latency ≤ 3000 events at the stated period;
- `battery_critical_pct < battery_low_pct`;
- at least one of `accel_enabled` / `step_counter_enabled` stays on.

Config lifecycle: `PUT /devices/{id}/config` merges `config`+`overrides`,
validates, bumps `desired_revision` only on change, requires matching
`base_revision` when supplied (`409` stale), and records history. Devices with
unknown/pre-0.4 version also get a best-effort legacy `set_config` subset
wake-hint (300 s TTL). Watch fetches via `GET /config?since_revision=&app_version_code=`
(returns `unchanged: true` when unchanged unless capability changed), filters
keys by version, and acks via `POST /config/ack` with
`applied/pending_restart/rejected`. Rollback copies a historical snapshot into
a new revision; history is append-only. Watch `WatchConfig.kt` mirrors bounds
and is checked by `WatchConfigSpecTest`.

## Audio notes and voice flow

`POST /audio` accepts WAV clips up to 120 s (+1 s clock tolerance) with optional
`chain_id`/`part_index`/`is_final`, capture timestamp/clock source, and optional
session link. Clips are stored once per id (exact replay returns existing; a
different hash conflicts). New clips schedule background transcription using
the shared `voice` Whisper STT with a process-wide concurrency cap (default 1,
`POTAETO_WEARABLE_STT_CONCURRENCY`), bounded retries (3), stale `processing`
reclaim (10 min), sanitized path-redacted errors, and a periodic drain. Non-empty
transcripts create/update a draft Note (`source="voice"`, `anchor_type="audio"`,
`anchor_id=chain_id or clip_id`, tags `watch`/`voice-note`); all segments in a
chain share one note ordered by `part_index`. Silence creates no note; confirmed
notes are never rewritten by later segments; `captured_at` falls back to
`created_at` for untrusted clocks.

## API contract summary and flags

- **Auth and scope:** all routes require `require_device`; reads/writes are
  scoped to `ctx.user_id`; a foreign id behaves as not found (`404`). Unknown or
  cross-user audio clip IDs conflict without leaking metadata.
- **Errors:** validation `400`/`422`, size `413`, stale/sealed/conflict `409`,
  missing/foreign `404`, rate limit `429`.
- **Feature flags / env:** `POTAETO_WEARABLES_DIR`,
  `POTAETO_WEARABLES_MAX_COMPRESSED_BYTES` (8 MiB),
  `POTAETO_WEARABLES_MAX_UNCOMPRESSED_BYTES` (64 MiB),
  `RATE_LIMIT_WEARABLES_{ANALYZE,COMPLETE,ANALYSIS}_PER_MIN`,
  `POTAETO_WEARABLES_DAILY_ENABLED` (nightly job/memory, default off),
  `POTAETO_WEARABLES_AWARENESS_ENABLED` (body prompt line, default off),
  `POTAETO_WEARABLE_STT_CONCURRENCY`.
- **Tool gating:** read tools require interactive `include_wearables`; background
  registries never get them (silent-archive doctrine). `wearables_rollup` is
  job-only via `include_wearables_jobs`.
- **Dependencies/external:** `memory` (episodic memories), `notes` (voice-note
  drafts), `voice` (Whisper STT). The watch is standalone (no phone companion
  app, no cloud relay; uploads go only to the paired core over LAN/HTTPS).
- **Known gap:** raw chunk retention pruning is not implemented; `retention_days`
  is stored in the config spec but does not delete chunks. `wearables_daily`
  memory/job are opt-in.

## Privacy and invariants

- Data is opt-in personal sensing, not medical telemetry or diagnosis; avoid
  clinical claims and false precision, and surface coverage/quality/validity.
- Never commit device serials, MAC addresses, private hosts/IPs, tokens, or raw
  payloads. Tools never return manifests, raw series, chunk lists, GPS
  coordinates, or arbitrary `body_json`.
- Store uploads verify hash, size, schema, and path containment before atomic
  write; audio errors are truncated and path-redacted before persistence.
