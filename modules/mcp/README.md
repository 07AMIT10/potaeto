# Context MCP

Repository docs: [Architecture](../../docs/ARCHITECTURE.md) · [Patterns](../../docs/PATTERNS.md) · [Module guide](../../docs/MODULE_GUIDE.md) · [Module catalog](../../docs/MODULES.md).

Read-only Potaeto context server for OpenCode and other MCP clients. It serves
bounded memory/notes/journal/chat/telemetry searches, record retrieval,
timelines, inventory, and guarded read-only SQL over the four Potaeto SQLite
stores through stdio (SSH forced command) and loopback Streamable HTTP.

## Owned surfaces

| Surface | Paths |
|---|---|
| Backend | `apps/orchestrator/app/modules/mcp/` |
| Backend tests | `apps/orchestrator/tests/test_mcp_*.py` (fixtures in `tests/mcp_fixtures.py`) |
| Deploy | `deploy/mcp/` (`potaeto-mcp@.service`, `run-stdio.sh`, `rollout.sh`, `README.md`) |
| Docs | `modules/mcp/` |

There is no frontend, native plugin, or database table ownership. The module
descriptor (`module.py`) exists for catalog/ordering metadata only: the MCP
server is a standalone process and is not mounted in the core FastAPI app, so
the module contributes no routers, tools, or lifecycle hooks and
`app/modules/mcp/__init__.py` exports no symbols.

## Entrypoints and protocol surface

- Standalone stdio: `python -m app.modules.mcp.stdio` (stdout reserved for MCP
  JSON-RPC; logs go to stderr).
- Standalone HTTP: `python -m app.modules.mcp.http`; `--check` prints JSON
  config/DB readiness and exits non-zero if the primary DB is unreadable.
- SDK: `mcp==2.4.1` (`MCPServer`); HTTP uses Streamable HTTP at `/mcp` with a
  `GET /healthz` custom route returning `{status, role, version, db_ok}`.
- Python surfaces (internal to tests/tools): `config.load_settings`/`McpSettings`,
  `db.DatabaseAdapter`, `service.PotaetoService`, `server.build_server`,
  `http.create_http_app`.
- Server name `potaeto`; resources `potaeto://overview`, `potaeto://sources`,
  `potaeto://schema`.
- Tools (all annotated read-only, non-destructive):
  - `search(query, sources?, since?, until?, limit=10, match="any"|"all")`
  - `recall(query, sources?, since?, until?, limit=8, max_chars=12000)`
  - `get(id, kind?, include?, limit=200, max_chars=20000)`
  - `list(source, since?, until?, limit=20, offset=0, status?, kind?, conversation_id?, query?)`
  - `timeline(since?, until?, sources?, limit=50, order="desc"|"asc")`
  - `overview()`
  - `query(sql, database="potaeto"|"telemetry"|"host"|"papers", limit=200)`

Search/recall sources: `journal`, `voice`, `chat`, `note`, `memory`,
`movement`, `place`, `wearable_day`, `goal`, `work` (reading/library/books),
`paper`, `pattern`. List/get additionally support `conversation`, `message`,
`wearable`, `episode`, `job`, plus aliases (`chat`, `voice_note`, `book`,
`reading`, etc.). Default search excludes deleted/retracted records and
dismissed movement sessions; missing tables degrade gracefully with warnings.

## Key concepts

- **Read-only by construction.** Every connection opens with SQLite `mode=ro`,
  `PRAGMA query_only=ON`, and `busy_timeout`; the SQL tool adds an authorizer,
  table allowlist minus sensitive tables, denied metadata/functions, SQLite
  limits, a progress-handler timeout, and row/cell caps.
- **Curated first, SQL escape hatch.** `recall` is the primary tool for "I told
  Potaeto…" questions; `search` returns compact ranked hits; `get` auto-detects
  record kind; `list`/`timeline`/`overview` cover inventory and chronology;
  `query` is for precise allowlisted SQL when curated tools are insufficient.
- **Ranking and budgets.** Per-source weights fused with rank decay
  (`weight / rank^0.7`), source-diverse recall with char budgets and truncation
  flags, and explicit `source_counts`/`shown_counts`/`next_calls` hints.
- **Date handling.** Date-only `since`/`until` bounds use the configured
  `POTAETO_USER_TZ`; stored timestamps may be ISO, naive UTC, local dates, or
  epoch milliseconds.
- **Deployment is local-only.** Primary OpenCode transport is stdio over SSH
  with a dedicated `restrict,command=...` key; HTTP binds loopback only
  (`127.0.0.1`, blue port 8020 / red 8021 in the deploy layout), requires a
  bearer token, and rejects unapproved `Origin`/`Host`. Blue/red releases use
  immutable directories and symlink rollout/rollback.

## Commands

```bash
python3 scripts/modules.py test mcp
cd apps/orchestrator && .venv/bin/pytest tests/test_mcp_*.py -q
apps/orchestrator/.venv/bin/python scripts/mcp_bench.py --mode service --iterations 20
apps/orchestrator/.venv/bin/python scripts/mcp_bench.py --mode stdio
cd apps/orchestrator && .venv/bin/python -m app.modules.mcp.http --check
python3 scripts/modules.py check
python3 scripts/check_boundaries.py
bash scripts/check-pii.sh
```

Deployment, key setup, rollback, and security verification steps are in
`deploy/mcp/README.md`.

## Docs index

- [DESIGN.md](DESIGN.md) — architecture, stores, tools, security, deployment
- [PATTERNS.md](PATTERNS.md) — implementation/security/testing patterns
- [AGENTS.md](AGENTS.md) — working guide for agents
- [docs/potaeto-mcp-design.md](docs/potaeto-mcp-design.md) — approved design spec (pre-move paths such as `app/mcp` correspond to `app/modules/mcp`)
- [docs/potaeto-mcp-plan.md](docs/potaeto-mcp-plan.md) — implementation plan
- [docs/potaeto-mcp-verification.md](docs/potaeto-mcp-verification.md) — automated/live/security/benchmark verification report
- `deploy/mcp/README.md` — operator deployment and rollout runbook
