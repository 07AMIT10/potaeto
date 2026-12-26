# Telemetry

Repository docs: [Architecture](../../docs/ARCHITECTURE.md) · [Patterns](../../docs/PATTERNS.md) · [Module guide](../../docs/MODULE_GUIDE.md) · [Module catalog](../../docs/MODULES.md).

Separate, single-writer SQLite stores for sensor and host telemetry: typed raw
frames, 1m/1h/1d rollups, retention pruning, normalized read helpers, a batched
writer, the host sampler script/systemd units, and a resumable backfill from
legacy `serial_events`.

## What this module owns

- `telemetry.db`: typed `sensor_samples`, rollups `telemetry_1m`/`_1h`/`_1d`,
  and `telemetry_meta` (schema version, backfill and rollup watermarks).
- `host.db`: `host_samples`, rollups `host_1h`/`_1d`, and `host_meta` (schema
  version, last prune time).
- Path resolution, connection pragmas, frame canonicalization/pressure
  normalization, the bounded `TelemetryWriter` thread, rollup maintenance and
  catch-up, retention pruning with incremental vacuum, history-query tier
  selection, the host sampler, and legacy backfill/verification tooling.
- No HTTP router or frontend: the hardware module's
  `/v1/hardware/telemetry/history` endpoint reads these stores through this
  module's helpers, and `/v1/health?deep=1` reports writer stats/store sizes.

## Surfaces and owned paths

- Backend package: `apps/orchestrator/app/modules/telemetry/` (`schema.py`,
  `host_schema.py`, `connection.py`, `normalize.py`, `pressure.py`,
  `writer.py`, `rollups.py`, `query.py`, `runtime.py`, `config.py`,
  `backfill.py`, `host_sample.py`, `module.py`).
- Deploy units (`paths.deploy`): `deploy/potaeto-host.service`,
  `deploy/potaeto-host.timer`.
- Operational scripts consuming this module: `scripts/host-sample.py`,
  `scripts/backfill-telemetry.py`.
- Manifest: `modules/telemetry/module.toml` (`order = 5`, `depends_on = []`,
  `frontend_depends_on = []`).
- Backend tests: `apps/orchestrator/tests/test_telemetry_*.py`,
  `test_host_sample.py`, `test_health_snapshot.py`.

## Public API and types

`app.modules.telemetry` (`__init__.py`) is the stable public root:

- Connections: `connect_telemetry_db`, `connect_telemetry_readonly`,
  `connect_host_db`, `connect_host_readonly`.
- Normalization: `canonicalize_sample`, `normalize_pressure_hpa`,
  `normalize_pressure_fields`, `PRESSURE_KPA_THRESHOLD` (200.0),
  `PRESSURE_KPA_SCALE` (10.0), `PRESSURE_FIELDS`.
- Writer: `TelemetryWriter` (`submit`, `submit_payload`, `start`, `stop`,
  `flush`, `stats`).
- Rollups/retention: `maintain_rollups`, `catch_up_rollups`, `needs_catch_up`,
  `rebuild_rollup`, `prune_telemetry`.
- Reads: `query_history`, `resolve_bucket`, `MAX_HISTORY_POINTS` (2000),
  `MAX_HISTORY_BUCKET_S` (86400).
- Runtime/schema: `resolve_storage_paths`, `telemetry_active`,
  `ensure_telemetry_schema`, `SENSOR_SAMPLE_COLUMNS`,
  `TELEMETRY_SCHEMA_VERSION`.

Module-internal entry points used by scripts/peers: `host_sample.main`,
`collect_host_sample`, `maintain_host_rollups`, `prune_host`,
`host_schema.ensure_host_schema`, `backfill.backfill_sensor_events`,
`verify_backfill`, and `module.MODULE` (`configure`/`startup`/`shutdown`).

## Key concepts

- **Typed raw frames:** one row per accepted sensor frame in `sensor_samples`
  (server receive time `ts_ms` in UTC epoch ms, source `usb`/`ble`,
  environment/IMU/state fields, `quality` bitmask, unknown fields in
  `extra_json`). Missing readings are `NULL`, never zero.
- **Rollups are derived:** `1m` aggregates raw, `1h` aggregates `1m`, `1d`
  aggregates `1h` (weighted by per-field counts, with `state_last`); `host_1h`
  aggregates `host_samples`, `host_1d` aggregates `host_1h`. Rollups are
  rebuilt whole-bucket and idempotent.
- **Single writer per file:** the core owns `telemetry.db` through one
  `TelemetryWriter` thread; the systemd timer (`scripts/host-sample.py`) owns
  `host.db`. Readers use `mode=ro` connections with `query_only=ON`.
- **Retention:** sensor raw 7 days, `1m` 180 days, `1h` 5 years, `1d` forever;
  host raw 30 days, `1h` 2 years, `1d` forever. Deletes run in bounded batches;
  telemetry reclaims free pages via incremental vacuum.
- **History tiers:** `query_history` picks `raw` (≤6h window and ≤60s bucket),
  `1h` (windows >90d or bucket ≥1800s), or `1m`, widens the bucket instead of
  dropping points, and caps at 2000 points / 1-day buckets.
- **Migration path:** legacy rows in app DB `serial_events` can be copied into
  `sensor_samples` by `scripts/backfill-telemetry.py` with a resumable
  watermark and verification report; history uses rollups unless
  `POTAETO_TELEMETRY_SOURCE=legacy`.

## Commands and tests

```bash
python3 scripts/modules.py test telemetry
cd apps/orchestrator && uv run --extra dev pytest tests/test_telemetry_writer.py -q
cd apps/orchestrator && uv run --extra dev pytest tests/test_telemetry_rollups.py -q
cd apps/orchestrator && uv run --extra dev pytest tests/test_host_sample.py -q

# One host sample (same entry point as the systemd timer):
apps/orchestrator/.venv/bin/python scripts/host-sample.py --db <path-to-host.db>

# Backfill legacy serial_events (stop potaeto-core first; verified):
apps/orchestrator/.venv/bin/python scripts/backfill-telemetry.py --db <app.db> --telemetry-db <telemetry.db> --verify
```

`deploy/potaeto-host.timer` schedules the service every 60s. The host sampler
creates/upgrades `host.db` idempotently and runs independently of the core.

## Docs

- [DESIGN.md](DESIGN.md) — architecture, schemas, writer/rollup/query/sampler/
  backfill flows, API boundary, flags, dependencies.
- [PATTERNS.md](PATTERNS.md) — single-writer, privacy, retention, testing
  patterns, pitfalls.
- [AGENTS.md](AGENTS.md) — read order, owned paths, recipes, commands,
  boundaries.
- [docs/telemetry-foundation-plan.md](docs/telemetry-foundation-plan.md) —
  implementation plan and task/test mapping.

> Files under `docs/` are dated historical designs/specs/plans for this module; many retain pre-module paths (for example `app/...` or `src/lib/...`). Treat the current code, this README, and `DESIGN.md` as authoritative; use dated files for rationale, invariants, and rollout history.
