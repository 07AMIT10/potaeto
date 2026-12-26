# Context MCP — Agent Guide

Repository docs: [Architecture](../../docs/ARCHITECTURE.md) · [Patterns](../../docs/PATTERNS.md) · [Module guide](../../docs/MODULE_GUIDE.md) · [Module catalog](../../docs/MODULES.md).

## Read order

1. This file, then `modules/mcp/README.md`, `DESIGN.md`, `PATTERNS.md`.
2. `modules/mcp/module.toml` for owned paths and deps.
3. Backend files under `apps/orchestrator/app/modules/mcp/` and tests
   `apps/orchestrator/tests/test_mcp_*.py` (fixtures `tests/mcp_fixtures.py`);
   deploy artifacts under `deploy/mcp/`.
4. `deploy/mcp/README.md` for operator deployment/rollout/SSH setup;
   `modules/mcp/docs/` has the design spec, plan, and verification report
   (older docs refer to `app/mcp`, now `apps/orchestrator/app/modules/mcp`).

## Ownership and dependencies

- Owned paths: backend `apps/orchestrator/app/modules/mcp/`, tests
  `apps/orchestrator/tests/test_mcp_*.py`, deploy `deploy/mcp/`, docs
  `modules/mcp/`.
- Declared backend deps (`module.toml`): none. Declared frontend deps: none.
  The module is a standalone read-only process; it does not import other
  feature modules, and its descriptor contributes no routers/tools/lifecycle
  hooks. Do not mount it in `app/main.py` or add a core route for it.
- `__init__.py` intentionally exports nothing; entrypoints are
  `app.modules.mcp.stdio` and `app.modules.mcp.http` (plus `--check`).

## Common tasks

- **Change tools/sources:** for a tool/resource edit `server.py` (thin
  `asyncio.to_thread` handler, read-only annotations) + `service.py`; for a
  source/kind extend `sources.py` (search/recall) and `records.py`
  (get/list/timeline/auto-detect), and update `SUPPORTED_SOURCES`,
  `LIST_SOURCES`, `GET_KIND_ORDER`, aliases, `overview` catalog/counts, tests,
  and fixtures. Keep missing-table degradation and deleted/retracted filters.
- **Change guards/limits/ranking:** `db.py` (`SENSITIVE_TABLES`,
  `_DENIED_FUNCTIONS`, `_SQLITE_LIMITS`, `run_query`), `service.py`, `text.py`,
  and their tests; never add a write path. `service.schema()` filtering must
  match the deny lists.
- **Change transports/config:** `config.py`, `http.py`, `stdio.py`,
  `server.py` (`/healthz`); preserve loopback-only, bearer auth, Origin/Host
  validation, body cap, stderr-only logs, and `--check`.
- **Change deployment:** `deploy/mcp/{potaeto-mcp@.service,run-stdio.sh,rollout.sh,README.md}`;
  update `test_mcp_deploy_templates.py` invariants (loopback, no token in logs/
  args, env 0600, atomic symlink switch, health-failure restore, rollback,
  PII-safe placeholders).

## Commands

```bash
python3 scripts/modules.py test mcp
cd apps/orchestrator && .venv/bin/pytest tests/test_mcp_*.py -q
apps/orchestrator/.venv/bin/python scripts/mcp_bench.py --mode service --iterations 20
cd apps/orchestrator && .venv/bin/python -m app.modules.mcp.http --check
python3 scripts/modules.py check
python3 scripts/check_boundaries.py
bash scripts/check-pii.sh
```

Run module-scoped tests and checks above; do not run the full suite or
formatters unless the task asks.

## Do not touch

- Other modules' code/schema, `apps/orchestrator/app/main.py`, core routers,
  SQLite write paths, or generated catalog/overlay files.
- Sensitive-table denies, SQL authorizer/function denials, loopback/auth/Origin
  guards, or request/output caps without updating design/tests.
- Never commit real tokens, private paths, hostnames, personal data, live
  verification output, or credentials; use neutral placeholders and follow
  `docs/PII_POLICY.md`.

## Definition of done

- Tool/service changes keep output bounded, read-only, and source-filtered;
  focused tests and `python3 scripts/modules.py test mcp` pass.
- `python3 scripts/modules.py check`, `python3 scripts/check_boundaries.py`, and
  `bash scripts/check-pii.sh` pass; docs/runbook reflect config or deploy changes.
- Deploy changes preserve loopback-only binding, forced-command stdio hardening,
  blue/red atomic rollout/rollback, and secret hygiene.
