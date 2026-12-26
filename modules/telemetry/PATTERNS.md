# Telemetry — Patterns

Module invariants, privacy rules, testing patterns, and pitfalls. Shared
patterns live in `docs/PATTERNS.md`.

## Invariants

- **One writer per sidecar file.** The core owns `telemetry.db` via one
  `TelemetryWriter` thread (plus the maintenance connection); the host timer
  owns `host.db`. Readers use `connect_*_readonly` (`mode=ro`, `query_only=ON`).
  Never open a writer in a request path or run two writers on one WAL file
  (SQLite 3.45.1 WAL-reset risk).
- **Schema is idempotent and versioned.** `ensure_telemetry_schema` /
  `ensure_host_schema` run on connection setup and record versions in
  `telemetry_meta`/`host_meta`; host upgrades are additive (`ADD COLUMN`). The
  sampler must create its store on a fresh boot before the core starts.
- **Raw telemetry never returns to the app DB.** `serial_events` keeps only
  non-telemetry serial events after cutover; backfill advances
  `backfill_last_id` atomically per batch. Never reset or coerce a corrupt
  watermark (hard error).
- **Rollups are derived and idempotent.** Whole-bucket delete + rewrite from
  the tier below, weighted by per-field counts; missing readings stay `NULL`,
  never zero; empty field sums yield `NULL` averages; `state_last` is the last
  non-null state in bucket order.
- **UTC epoch ms everywhere.** Bucket boundaries are floored UTC ms; rollups
  and queries do no timezone/calendar arithmetic.
- **Retention is bounded.** Deletes use allowlisted `(table, column)` targets in
  bounded batches; telemetry keeps raw 7d, `1m` 180d, `1h` 1825d, `1d` forever
  and runs bounded incremental vacuum; host prunes raw 30d and `host_1h` 730d at
  most once per hour.
- **Writer never blocks producers.** Full queue drops the oldest sample and
  counts it; duplicate `device_ms` within 2s are counted and dropped; failed
  batches roll back while the thread keeps running; `stop()` drains leftovers
  from the caller; `start()` never spawns a second live thread.
- **Maintenance is a resilient sidecar.** Catch-up and periodic maintenance run
  off the event loop (shielded worker on cancel/shutdown) and log failures
  instead of crashing the core. In-memory cores use scratch paths and skip
  maintenance; scratch dirs are removed on shutdown.

## Privacy and security

- Host sampling is aggregate-only: no process names, window titles, keystrokes,
  screenshots, or audio. The state file holds only previous `/proc/stat`
  counters/timestamp, written atomically beside `host.db`.
- Keep permissions private: the host unit uses `UMask=0077` and the data
  directory is the only writable path; backups treat these stores as private.
- Health endpoints expose counters/store sizes only, never absolute paths; error
  messages must not leak paths or raw payloads.
- Tests, fixtures, and docs use synthetic data and neutral paths only; never
  include real home telemetry or personal host details.

## Implementation and testing patterns

- Keep `schema.SENSOR_SAMPLE_COLUMNS`, `normalize.SensorSample`, and
  `writer._INSERT_SQL` aligned (import-time contract check); rollups assert
  required source columns. Pressure normalization lives in `pressure.py` with no
  hardware imports; `normalize.py` must import before hardware bridges (see
  `test_telemetry_imports.py`); `hardware/telemetry.py` only re-exports.
- Query SQL builds only from fixed field/column maps — never interpolate
  caller-supplied names; return empty for non-finite bounds; clamp points and
  bucket width. Watermark helpers treat invalid stored values as hard errors.
  History source selection follows `Settings.telemetry_source`; only `legacy`
  disables rollups, and empty rollups fall back only when `serial_events` has
  rows for the window.
- Tests use `tmp_path` sidecar files, fixed `now_ms`/timestamps, and explicit
  schema setup; never rely on real user data or wall time. Coverage spans
  schema/normalize, writer batching/backpressure/dedupe/shutdown, rollups and
  retention (`test_telemetry_rollups.py`), history tiers/fallback
  (`test_telemetry_history_rollup.py`), wiring/lifespan/health
  (`test_telemetry_wiring.py`), backfill (`test_telemetry_backfill.py`),
  imports, acceptance latency, host sampler, and health snapshot.
- `test_telemetry_wiring.py` proves app creation starts no writer thread,
  maintenance survives failures, and in-memory DBs keep stores out of cwd. Host
  tests inject `now_ms`/state/counters and assert best-effort `None` for
  unreadable `/proc` files.

## Pitfalls

- `QUALITY_DUPLICATE` (8), `QUALITY_GAP_ADJACENT` (1), and `QUALITY_ALIAS_ONLY`
  (4) are defined but not emitted today; duplicates are counted only in
  `TelemetryWriter.stats()["duplicates"]`. Do not expect stored rows to carry
  the duplicate bit.
- Host rollups rebuild only the last two closed `host_1h`/`host_1d` buckets per
  run; a long timer outage leaves intermediate host rollups missing, and
  `host_1d` depends on hourly rows. Do not assume automatic backfill after gaps.
- **`resolve_bucket`** may widen/snap the requested bucket; callers must echo
  the effective bucket, not the requested width. `POTAETO_TELEMETRY_SOURCE` has
  no dual-read mode; any non-`legacy` value behaves as `new`.
- **Retention/catch-up:** `catch_up_rollups` clamps to raw retention (7d); older
  history relies on already-built rollups. Never prune rollup tiers before raw
  is disposable.
- **Backfill:** `sensor_samples` has no unique timestamp constraint; re-copy
  protection relies solely on `backfill_last_id` and the CLI lock/stop-core
  guard. Never run backfill concurrently with the core.
