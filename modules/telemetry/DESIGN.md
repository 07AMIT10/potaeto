# Telemetry — Design

## Architecture

Three SQLite files with one writer each: `potaeto.db` (app DB — chat, memory,
tasks, patterns/episodes, legacy `serial_events` for non-telemetry events),
`telemetry.db` (`sensor_samples` + `telemetry_1m`/`_1h`/`_1d` +
`telemetry_meta`, written by the core's single `TelemetryWriter` thread), and
`host.db` (`host_samples` + `host_1h`/`_1d` + `host_meta`, written only by the
`host_sample` process from the systemd timer). Readers open `mode=ro`
connections.

Path resolution (`config.resolve_telemetry_paths`) defaults both stores next to
the core DB and honors `POTAETO_TELEMETRY_DB_PATH`/`POTAETO_HOST_DB_PATH`. For
an in-memory core with unset paths, `runtime.resolve_storage_paths` allocates a
scratch directory (removed on shutdown) and `telemetry_active` returns false so
tests/one-off cores skip maintenance. `runtime.configure` resolves paths, opens
the maintenance connection, ensures the schema, and constructs `TelemetryWriter`
without starting it; `startup` starts the writer thread, runs `catch_up_rollups`
once in a worker thread when durable (`run_in_thread` shields the worker from
cancellation), then starts the maintenance loop; `shutdown` cancels maintenance,
drains the writer via `asyncio.to_thread(writer.stop)`, closes the connection,
and removes the scratch directory.

## Data model and schema

Schemas are idempotently created in the sidecar databases (not via app DB
migrations).

### `telemetry.db` (`schema.py`, `TELEMETRY_SCHEMA_VERSION = 1`)

- `sensor_samples`: `id INTEGER PRIMARY KEY` (no AUTOINCREMENT), `ts_ms`
  (server receive time, UTC epoch ms), `source` (`usb`|`ble`), `device_ms`
  (firmware uptime, diagnostic only), `temp_c`, `hum_pct`, `press_hpa`, `light`
  (APDS clear channel, not lux), `sound` (firmware level index), `prox`,
  `ax..az`, `gx..gz`, `mx..mz`, `state` (canonical name), `state_code`,
  `gesture`, `confidence`, `error_code`, `quality` (bitmask default 0),
  `extra_json` (default `{}`). Indexes: `idx_sensor_samples_ts(ts_ms)`,
  `idx_sensor_samples_src_ts(source, ts_ms)`; duplicate timestamps allowed.
- `telemetry_meta(key PRIMARY KEY, value)`: `schema_version`,
  `backfill_last_id`, `last_rollup_ms`.
- `telemetry_1m`/`_1h`/`_1d` (`WITHOUT ROWID`): `bucket_ms` PK, `n`, per-field
  counts `n_temp/n_hum/n_press/n_light/n_sound/n_prox`, `temp_avg/min/max`,
  `hum_avg/min/max`, `press_avg/min/max`, `light_avg/max`, `sound_avg/max`,
  `prox_avg/min`, `state_last`.
- `ensure_telemetry_schema` converts legacy stores to
  `auto_vacuum=INCREMENTAL` once (running `VACUUM` if needed), then applies all
  DDL + version upsert in one transaction.

### `host.db` (`host_schema.py`, `HOST_SCHEMA_VERSION = 2`)

- `host_samples`: `ts_ms INTEGER PRIMARY KEY`, `cpu_pct`, `load1`,
  `mem_used_pct`, `mem_avail_mb`, `swap_used_mb`, `cpu_temp_c`, `battery_pct`,
  `battery_state`, `ac_online`, `lid_open`, `session_locked`, `idle_s`,
  `disk_used_pct`, `disk_free_gb`, `wifi_rssi_dbm`, `uptime_s`,
  `cgroup_mem_mb`, `extra_json`.
- `host_meta(key PRIMARY KEY, value)`: `schema_version`, `last_prune_ms`.
- `host_1h`/`host_1d` (`WITHOUT ROWID`): `bucket_ms` PK, `n`, per-field
  `n_<field>` + `avg/min/max` for `HOST_ROLLUP_FIELDS` (`cpu_pct`, `load1`,
  `mem_used_pct`, `mem_avail_mb`, `swap_used_mb`, `cpu_temp_c`, `battery_pct`,
  `disk_used_pct`, `disk_free_gb`, `wifi_rssi_dbm`, `cgroup_mem_mb`, `idle_s`),
  and `<field>_last` for `battery_state`, `ac_online`, `lid_open`,
  `session_locked`.
- `ensure_host_schema` creates DDL, adds missing rollup columns via
  `ALTER TABLE ... ADD COLUMN`, and upserts the version in one transaction; safe
  from the timer before the core has started.

## Flows

**Normalization (`normalize.py`, `pressure.py`).**
`canonicalize_sample(event_type, payload, ts_ms=...)` folds `telemetry` (USB)
and `ble_telemetry` frames into
`SensorSample`: aliases for temperature/humidity/pressure/light/sound/proximity
and list/scalar IMU; pressure below 200 is kPa × 10 (1 decimal), ≥200 is hPa
unchanged; missing/unparseable/non-finite values become `None`; booleans are
not numbers. An all-zero environment block or lone `tempC == 0` is a
disabled-sensor sentinel: field(s) set to `None` with `QUALITY_SENTINEL` (2).
State resolves `s` string or numeric `state` code (0 BOOT … 7 SLEEPING, 8
ERROR); unknown keys go to `extra`. `QUALITY_GAP_ADJACENT=1`,
`QUALITY_ALIAS_ONLY=4`, `QUALITY_DUPLICATE=8` are defined but not emitted today.

**Batched writer (`writer.py`).** `TelemetryWriter` (defaults `queue_size=4096`,
`batch_size=500`, `flush_interval_s=1.0`, `dedupe_window_ms=2000`) drains a
bounded queue on one daemon thread with its own connection/schema. Producers
never block: a full queue drops the oldest queued sample (`dropped`). Frames
whose
`device_ms` matches one accepted within 2s (shared across USB/BLE, relative to
sample receive time) are dropped before enqueue (`duplicates`). Batches commit
once per fill or flush interval; a failed batch is rolled back and logged while
the thread continues. `stop()` wakes the thread with a sentinel, joins, then
drains leftovers from the calling thread. `stats()` returns `received`,
`written`, `dropped`, `duplicates`, `batches`, `last_flush_ms`, and
`queue_depth`; `submit_payload` canonicalizes first with receive time.
Connections (`connection.py`): WAL, `synchronous=NORMAL`, `busy_timeout=5000`,
`foreign_keys=OFF`, cache `-64000` KB, mmap 128 MB, `temp_store=MEMORY`,
`journal_size_limit` 64 MB, `secure_delete=OFF`, `auto_vacuum=INCREMENTAL`
(telemetry); host writer uses 8 MB cache / 32 MB mmap; read-only connections
use URI `mode=ro` + `query_only=ON`.

**Rollups and retention (`rollups.py`).** `maintain_rollups` rebuilds the last
two closed buckets of every tier (1m → 1h → 1d) and advances `last_rollup_ms`
only if already current. `catch_up_rollups` resumes from the watermark (or
greatest `1m` bucket / earliest retained raw sample), clamps to raw retention,
rebuilds day-sized chunks lowest tier first, and writes the watermark only
after the full range completes. `needs_catch_up` reports a stale/missing
watermark or missing recent `1m` buckets with raw frames. Weighted averages use
per-field `n_*`; whole buckets are deleted and rewritten atomically.
`prune_telemetry` deletes `sensor_samples` older than 7d, `telemetry_1m` older
than 180d, and `telemetry_1h` older than 5 years/1825d (keeping `telemetry_1d`
forever) in 5000-row batches via an allowlisted target map, then calls
`reclaim_free_pages` (bounded `incremental_vacuum(4096)` + passive WAL
checkpoint). The maintenance loop runs rollups + conditional catch-up every 60s
and prune every 15 minutes; failures are logged, never raised.

**History query (`query.py`).** `resolve_bucket(window_s, bucket_s)` picks
`raw`/`1m`/`1h`, snaps widths to whole tier rows, widens the bucket to keep
≤2000 points, and caps at 86400s. `query_history` aggregates allowlisted fields
(`temp`, `hum`, `press`, `light`, `sound`, `prox`) over half-open ms bounds,
weighting rollup averages by per-field counts, returning chronological
`{t: epoch_s, values}` rounded to 3 decimals. Hardware's
`/v1/hardware/telemetry/history` uses these helpers on a dedicated read-only
handle with a progress-handler budget and 60s cache, falling back to legacy
`serial_events` for `POTAETO_TELEMETRY_SOURCE=legacy`, missing telemetry path,
SQLite errors, or empty rollups when legacy rows exist; the response echoes the
effective widened bucket and `X-Telemetry-Source`.

**Host sampler (`host_sample.py`, deploy units).** `scripts/host-sample.py`
wraps `host_sample.main`. Each run resolves `host.db` (`--db`,
`POTAETO_HOST_DB_PATH`, or `POTAETO_DB_PATH` parent), loads previous
`/proc/stat` counters from `host-sample.state` next to `host.db`, opens the host
writer connection, ensures schema, reads `/proc`/`/sys`/logind best-effort (CPU
delta, load, memory/swap, thermals preferring `x86_pkg_temp`, battery/AC, lid,
lock/idle, disk, WiFi RSSI, uptime, cgroup memory), writes one sample, rebuilds
the last two closed `host_1h`/`host_1d` buckets, prunes at most once per hour
(`host_meta.last_prune_ms`; raw 30d, `host_1h` 730d, `host_1d` forever) in
5000-row batches, and atomically saves the new CPU counters. Missing files yield
`None`; no process names, window titles, keystrokes, screenshots, or audio are
collected. The unit runs every 60s with `Nice=10`, `UMask=0077`, and write
access only to the data directory.

**Legacy backfill (`backfill.py`, `scripts/backfill-telemetry.py`).**
`backfill_sensor_events(app_db, telemetry_db, batch_size=50000, limit=None)`
scans `serial_events` for `telemetry`/`ble_telemetry` rows with
`id > backfill_last_id`, canonicalizes with `ts_ms = created_at * 1000`, inserts
`sensor_samples`, and advances the watermark in the same transaction per batch
(invalid JSON/non-object payloads are skipped but advance it). `verify_backfill`
compares row counts and per-field averages (`temp_c`, `hum_pct`, `press_hpa`,
`light`, `sound`, `prox`) over the covered window with tolerance. The CLI opens
the app DB read-only, holds an advisory lock beside `telemetry.db`, refuses to
run while `potaeto-core` is active (unless `--allow-online` or
`POTAETO_BACKFILL_ALLOW_ONLINE=1`), and returns nonzero on `--verify` mismatch.

## API boundary, flags, dependencies

No router is mounted here. Consumers use Python helpers; history reads follow
`POTAETO_TELEMETRY_SOURCE` (`new` default; only `legacy` reads `serial_events`;
no dual-read mode). Deep health reports writer `queue_depth`/`dropped`/
`written`, `db_size_mb`, `host_db_size_mb` without paths. Settings:
`POTAETO_DB_PATH`, `POTAETO_TELEMETRY_DB_PATH`, `POTAETO_HOST_DB_PATH`. No
telemetry kill switch; retention windows are constants in
`rollups.py`/`host_sample.py`. Awareness is gated separately by
`POTAETO_AWARENESS_ENABLED` in patterns/kernel.

Declared module deps: none (`depends_on = []`); `hardware` and `patterns` depend
on telemetry. External/operational: systemd units in `deploy/`,
`scripts/host-sample.py`, `scripts/backfill-telemetry.py`,
`scripts/backup.sh`/`restore.sh`, Linux `/proc`/`/sys`/logind, and optional
legacy `serial_events`. Telemetry must not import hardware bridges (pressure
helpers live here to avoid a cycle; `hardware/telemetry.py` re-exports them).
