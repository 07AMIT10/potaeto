# Context MCP — Design

## Architecture

`apps/orchestrator/app/modules/mcp/` is a standalone read-only server, not part
of the core FastAPI process. Its descriptor (`module.py`) registers no routers,
tools, or lifecycle hooks; entrypoints run directly:

- `config.py` — `McpSettings`, `load_settings(environ=None, transport="stdio")`,
  `ensure_loopback`; resolves the four store paths and validates role/host/port/
  bounds/timezone.
- `db.py` — `DatabaseAdapter`: lazy per-call read-only connections, cached table
  lists, `rows()` for trusted SQL, and `run_query()` guarded SQL. A per-adapter
  `RLock` serializes local reads to reduce WAL read contention.
- `text.py` — query tokenization (quotes, stopword/filler stripping, ≤16 terms,
  ≤8 phrases), safe FTS5 builder, snippets, clipping, date/time parsing and
  timestamp matching across storage formats.
- `sources.py` — `SourceStore` per-source search/recall SQL and normalization
  (`SOURCE_WEIGHTS`, `SUPPORTED_SOURCES`, missing-table tolerance).
- `records.py` — `RecordStore`: kind detection, `get` with expansions,
  `list_source` filters/pagination, `timeline_source`.
- `service.py` — `PotaetoService`: `search`, `recall`, `get`, `list`,
  `timeline`, `overview`, `schema`, `query`, source aliases/intents, validation,
  and response char-budget enforcement.
- `server.py` — `build_server(settings, adapter=None)` builds `MCPServer` with
  instructions, seven tools, three resources, and cached `GET /healthz`.
- `http.py` — `create_http_app` wraps Streamable HTTP at `/mcp` with
  `SecurityMiddleware` (Host/Origin checks, bearer auth, loopback guard); `main`
  runs uvicorn or `--check`. `stdio.py` is the stderr-only stdio entrypoint.

Handlers run synchronous service code via `asyncio.to_thread` and map expected
errors (`ValueError`, `QueryError`, `DatabaseUnavailable`, sqlite/OS errors) to
MCP tool errors (`isError`).

## Data model and stores

MCP owns no tables and has no migrations. It reads four SQLite stores through
`DatabaseAdapter`:

| Store | Setting | Env | Default |
|---|---|---|---|
| primary | `db_path` | `POTAETO_DB_PATH` | `data/potaeto.db` |
| telemetry | `telemetry_db_path` | `POTAETO_TELEMETRY_DB_PATH` | `<db_dir>/telemetry.db` |
| host | `host_db_path` | `POTAETO_HOST_DB_PATH` | `<db_dir>/host.db` |
| papers | `papers_db_path` | `POTAETO_PAPERS_DB_PATH` | `<db_dir>/papers/papers.db` |

Primary tables touched include journal entries/segments/bubbles/FTS,
conversations/messages, notes, memories, movement sessions/places/samples,
wearables/daily rollups/audio clips, goals/milestones/progress, works/chapters/
bookmarks/progress, papers, patterns/episodes, and jobs. Papers sidecar tables
include `nodes`, `paper_explainers`; telemetry/host tables include
`sensor_samples`, `telemetry_1m/1h/1d`, `host_samples`, `host_1h/1d`. Missing
tables/stores are skipped with warnings rather than crashing.

**Sensitive tables are always denied** through curated reads, overview, schema,
and SQL: `devices`, `users`, `settings`, `journal_settings`, `pairing_codes`,
`client_operations`, `sync_changes`. Metadata/virtual tables
(`sqlite_master`/`schema`, `sqlite_sequence`, `dbstat`, `sqlite_dbpage/data/ptr`,
`fts5vocab`, `pragma_*`, `sqlite_*`) and `vec_*` are also excluded/denied.

## Flows and invariants

**Search.** Tokenize; normalize sources (aliases; unknown names warn; scalar
strings accepted). With no explicit `sources` and only source-intent terms
(e.g. "goals", "reading"), browse those sources via `list`-shaped hits.
Otherwise query requested sources with date filters and per-source candidate cap
(`min(200, max(limit*4, 60))`), then fuse by
`SOURCE_WEIGHTS[source] * (1 / position**0.7)`, deduped by `(source, id)` and
sorted by score/date. `match="all"` requires all FTS terms and post-filters
LIKE/Python sources. FTS sources (journal, messages, memories, works) use safe
quoted-prefix FTS5 and fall back to substring scoring when FTS is unavailable or
empty. Deleted journal/message/note/work rows, retracted/deleted memories, and
dismissed movement sessions are excluded.

**Recall.** Same search core, then diversify (best hit per matched source first,
round-robin with per-source/chat-conversation caps), dedupe journal-derived
memories and linked notes, expand source-specific context (journal summary +
transcript excerpt; voice transcript + linked note; chat hit with ±2 neighbor
messages; note quote/body/tags; memory metadata; movement stats/place/route
summary; wearable metrics; goal/milestone details; work progress; paper abstract;
pattern notes + episodes), and enforce `max_chars` with adaptive shrinking and
`truncated`, `source_counts`, `shown_counts`, `browsed_sources`, `next_calls`.

**Get/list/timeline/overview.** `get` auto-detects kind from date/prefix/table
lookups or resolves explicit kind/aliases, returns full records with related
items (movement route only with `include="route"`, decimated to ≤400 points), and
enforces `max_chars` (clipping nested content, setting `truncated`). `list`
supports source-specific filters (`status`, `kind`, `conversation_id`, `query`),
pagination (`limit≤100`, `offset`), movement filtered totals, and warnings.
`timeline` merges selected sources chronologically (default `journal, voice,
chat, note, movement, wearable_day`), returning `total`, `has_more`,
`source_counts`. `overview` reports server role/version/read-only/timezone/UTC/
local time, DB availability/size/table counts/schema version/sidecar counts,
per-source counts/latest timestamps, and `source_catalog`; `schema` lists
allowlisted table/column metadata.

**Guarded SQL (`query`).** One read-only `SELECT`/`WITH`/`EXPLAIN` statement
(non-empty, ≤50,000 chars) against an existing database; returns `{database,
columns, rows, row_count, truncated, limit}`. Enforces: `mode=ro` +
`query_only`; authorizer allowing only SELECT/READ/FUNCTION/RECURSIVE with
sensitive/metadata/table-valued-PRAGMA tables denied; denied functions
(`load_extension`, `readfile`, `writefile`, `edit`, `fts3_tokenizer`,
`sqlite_dbpage/data/ptr`, `randomblob`, `zeroblob`, `printf`, `format`, etc.);
SQLite allocation/expression/compound limits; progress-handler timeout (default
2 s, 0.05–60 s); row cap (`POTAETO_MCP_MAX_ROWS`, default 200, max 1000); cell
clipping at 4000 chars; blobs rendered `<blob:N bytes>`; non-row statements and
multi-statement SQL rejected.

**Transports.** HTTP binds loopback only (non-loopback config raises), requires
a bearer token (`hmac.compare_digest`), rejects duplicate/invalid `Host` (421)
and unallowlisted `Origin` (403; default empty rejects all browser origins)
including `/healthz`, caps request bodies (default 256 KiB), and enables SDK
DNS-rebinding checks. `/healthz` returns 200 when the primary DB is readable
else 503, exposing only `{status, role, version, db_ok}`. Stdio logs only to
stderr; startup failures exit 2.

## Security model and deployment

- **Data isolation:** all connections read-only; no write path, no shell, no raw
  media bytes; outputs are char/row bounded. Curated SQL and `query` share the
  sensitive-table deny list.
- **Transport isolation:** primary OpenCode transport is `ssh` with a dedicated
  key using `restrict,command="~/potaeto-mcp/bin/run-stdio.sh"`;
  `run-stdio.sh` clears caller `POTAETO_*` overrides, fixes role `blue` and data
  paths under `$HOME/potaeto/data`, and execs the blue release via a dedicated
  `~/potaeto-mcp/venv`. HTTP blue/red systemd user units run
  `python -m app.modules.mcp.http` from immutable release symlinks with
  `ProtectHome=read-only`, `ProtectSystem=strict`, `NoNewPrivileges`,
  `InaccessiblePaths` for `.ssh`/instance env files, and loopback ports
  8020/8021.
- **Rollout:** `deploy/mcp/rollout.sh <blue|red> <release-dir>` validates release
  under `~/potaeto-mcp/releases`, env file mode 600/role match, and distinct
  ports; atomically switches the role symlink, restarts the unit, polls
  `/healthz` requiring `status:"ok"`, matching `role`, and `db_ok:true`; records
  the previous target and restores it on failure. `--rollback` toggles back.
  Tokens live only in `0600` instance env files and are never logged/printed.
- **Repo hygiene:** docs/fixtures/tests use synthetic placeholders; run
  `bash scripts/check-pii.sh` before committing.

## Configuration and feature behavior

Environment (`config.py`): `POTAETO_DB_PATH`, `POTAETO_TELEMETRY_DB_PATH`,
`POTAETO_HOST_DB_PATH`, `POTAETO_PAPERS_DB_PATH`, `POTAETO_MCP_ROLE` (default
`local`; 1–32 alnum/`-`/`_`), `POTAETO_MCP_HOST` (`127.0.0.1`; must be loopback
in HTTP mode), `POTAETO_MCP_PORT` (`8020`), `POTAETO_MCP_TOKEN` (required for
HTTP), `POTAETO_MCP_ALLOWED_ORIGINS` (default empty), `POTAETO_MCP_QUERY_TIMEOUT_S`
(`2.0`, 0.05–60), `POTAETO_MCP_MAX_ROWS` (`200`, 1–1000),
`POTAETO_MCP_MAX_REQUEST_BYTES` (`256 KiB`, 1 KiB–16 MiB), `POTAETO_USER_TZ`
(validated IANA zone, else host zone/UTC), `POTAETO_MCP_VERSION` (`0.1.0`).

There are no feature flags or kill switches beyond fail-closed config checks:
HTTP refuses non-loopback hosts or missing token; unavailable databases report
degraded; sensitive tables are hardcoded deny rules.

**Dependencies/sidecars:** Python 3.11+, `mcp==2.4.1` (Starlette/uvicorn via
SDK), SQLite with FTS5; deploy uses an isolated `~/potaeto-mcp/venv`. No other
backend module is imported; SQL couples to other modules' table schemas, so
schema changes there must be checked against `sources.py`/`records.py` and MCP
tests.
