# Telemetry — Agent Guide

Repository docs: [Architecture](../../docs/ARCHITECTURE.md) · [Patterns](../../docs/PATTERNS.md) · [Module guide](../../docs/MODULE_GUIDE.md) · [Module catalog](../../docs/MODULES.md).

## Read order

1. `modules/telemetry/README.md` — surfaces, APIs, concepts.
2. `modules/telemetry/DESIGN.md` — schemas, writer/rollups/query/sampler/
   backfill flows, flags, dependencies.
3. `modules/telemetry/PATTERNS.md` — invariants, privacy, testing, pitfalls.
4. `modules/telemetry/AGENTS.md` (this file) — boundaries, recipes, commands.
5. `modules/telemetry/docs/telemetry-foundation-plan.md` for task history.
6. Code: `schema.py`/`host_schema.py`, `connection.py`, `normalize.py`,
   `writer.py`, `rollups.py`, `query.py`, `runtime.py`, `host_sample.py`,
   `backfill.py`, `module.py`.

## Owned paths and declared dependencies

- Backend: `apps/orchestrator/app/modules/telemetry/`.
- Deploy units: `deploy/potaeto-host.service`, `deploy/potaeto-host.timer`.
- Scripts consuming this module: `scripts/host-sample.py`,
  `scripts/backfill-telemetry.py`.
- Manifest/docs: `modules/telemetry/module.toml`, `modules/telemetry/*.md`,
  `modules/telemetry/docs/`.
- Tests: `apps/orchestrator/tests/test_telemetry_*.py`, `test_host_sample.py`,
  `test_health_snapshot.py`.
- Manifest deps: backend `depends_on = []`; frontend `frontend_depends_on = []`.

Telemetry is a foundation module: keep it free of imports from other modules
(especially hardware bridges). `hardware` and `patterns` import telemetry's
public root; expose needed helpers via `app.modules.telemetry` or documented
submodules rather than importing peers.

## Common-task recipes

- **Sensor field:** update `SENSOR_SAMPLE_COLUMNS` + DDL in `schema.py`,
  `SensorSample` + aliases/units in `normalize.py`, the writer row contract,
  rollup required/weighted fields/DDL (`rollups.py`, `schema.py`), `query.py`
  maps, and schema version. Existing stores need an idempotent
  `ALTER TABLE ADD COLUMN` upgrade; never edit a released schema in place.
- **Rollups/retention:** edit `rollups.py` (`host_sample.py` for host); keep
  delete+rewrite idempotency, per-field weighting, batch/allowlist safety, and
  watermark semantics; cover in `test_telemetry_rollups.py` / `test_host_sample`.
- **History reads:** adjust `query.py` tier/bucket rules and field maps; if
  endpoint behavior changes, coordinate with `modules/hardware` (`api.py`) and
  `test_telemetry_history_rollup.py`.
- **Writer behavior:** keep `submit` non-blocking, cross-transport dedupe by
  `device_ms`, rollback on failed batches, and drain on `stop()`; test in
  `test_telemetry_writer.py` and `test_telemetry_wiring.py`.
- **Host sampler:** update `host_schema.py` (versioned + additive) and
  `host_sample.py`; keep `/proc`/`/sys` reads best-effort and aggregate-only;
  verify via `apps/orchestrator/.venv/bin/python scripts/host-sample.py --db <temp-host.db>`.
- **Backfill:** preserve atomic batch + watermark writes, verification
  counts/averages, and the CLI stop-core/advisory-lock guard; test in
  `test_telemetry_backfill.py`.

## Commands and tests

```bash
python3 scripts/modules.py test telemetry
python3 scripts/modules.py test telemetry --backend
cd apps/orchestrator && uv run --extra dev pytest \
  tests/test_telemetry_writer.py tests/test_telemetry_rollups.py \
  tests/test_telemetry_schema.py tests/test_telemetry_wiring.py \
  tests/test_host_sample.py -q
apps/orchestrator/.venv/bin/python scripts/host-sample.py --db <path-to-host.db>
apps/orchestrator/.venv/bin/python scripts/backfill-telemetry.py --help
```

## What not to touch

- Do not edit other modules' code/tables, the app DB migration chain, generated
  catalog files, or hardware bridge protocol code from here.
- Do not add a second writer connection/path to `telemetry.db` or `host.db`;
  readers stay read-only. Do not import hardware into telemetry (pressure
  helpers live here to prevent a cycle).
- Do not expose absolute store paths, raw telemetry, or private host details in
  public responses, logs, tests, docs, or commits.
- Do not add network/cloud sync or extra analytics dependencies; stay on Python
  stdlib + SQLite.

## Definition of done

- Focused backend tests pass; schema/writer/rollup/query changes have tests at
  the matching layer.
- Single-writer, read-only reader, watermark, retention, and UTC-ms invariants
  hold; no unbounded deletes or event-loop blocking work added.
- `python3 scripts/modules.py validate` and
  `python3 scripts/check_boundaries.py` pass; manifest/docs updated if
  paths/flags/public API changed; no PII or real telemetry in diffs.
