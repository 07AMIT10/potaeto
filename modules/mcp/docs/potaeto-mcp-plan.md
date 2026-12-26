# Potaeto Context MCP Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** Add a read-only, secure MCP server (`app.mcp`) exposing unified Potaeto personal context to OpenCode over stdio-over-SSH and loopback Streamable HTTP, with blue/red deployment and full tests/benchmarks.

**Architecture:** `app/mcp` wraps official `mcp==2.4.1` `MCPServer` around a read-only SQLite `DatabaseAdapter` and a source-aware `PotaetoService`. Tool handlers stay thin; all search/recall/get/list/timeline/overview/query logic is synchronous service code run in a thread. Deployment artifacts use a blue/red symlink rollout against the same read-only DB.

**Tech Stack:** Python 3.11+, `mcp==2.4.1`, SQLite FTS5/WAL, Starlette/uvicorn (via SDK), pytest/pytest-asyncio, systemd user units, OpenSSH forced command.

**Spec:** `modules/mcp/docs/potaeto-mcp-design.md`

## Global Constraints

- MCP server is strictly read-only; no writes to any Potaeto SQLite database.
- Sensitive tables always blocked: `devices`, `users`, `settings`, `pairing_codes`, `client_operations`, `sync_changes`.
- HTTP host must be loopback (`127.0.0.1`/`::1`/`localhost`); HTTP requires non-empty bearer token and rejects unapproved `Origin`.
- Tool results bounded: search/recall/get/list/timeline caps; SQL timeout default 2s, max rows 200, cell cap 4000 chars.
- No PII/secret/home paths/hostnames in tracked files; use neutral placeholders.
- All commits use GitHub noreply identity; `scripts/check-pii.sh` clean before push.
- Do not change Potaeto core runtime behavior on this branch; only add `app/mcp`, dependency, tests, deploy templates/docs, benchmark script.

## Review Focus

- Query containing FTS syntax/punctuation or only stopwords must not crash or return the whole corpus.
- SQL tool attempts (`PRAGMA`, `ATTACH`, `INSERT`, `load_extension`, `devices`/`settings` read, long cross join) must be rejected/aborted safely.
- Missing/older tables or empty databases must degrade gracefully in search/recall/overview rather than 500.
- Date filters on mixed timestamp formats (`Z`, space, offsets, epoch ms, local dates) must bound correctly and inclusively.
- Concurrent reads while prod writes/checkpoints must never lock out or mutate the DB; HTTP/stdio processes must never expose secrets or block core health.

---

### Task 1: Dependency, settings, read-only database adapter

**Files:**
- Modify: `apps/orchestrator/pyproject.toml`, `apps/orchestrator/uv.lock`
- Create: `apps/orchestrator/app/mcp/__init__.py`, `config.py`, `db.py`, `text.py`
- Create tests: `apps/orchestrator/tests/mcp_fixtures.py`, `tests/test_mcp_db.py`, `tests/test_mcp_text.py`

**Interfaces:**
- `McpSettings` dataclass: `db_path`, `telemetry_db_path`, `host_db_path`, `papers_db_path` (Path), `role`, `transport`, `host`, `port`, `token`, `allowed_origins: tuple[str,...]`, `query_timeout_s`, `max_rows`, `max_request_bytes`, `version`.
- `load_settings(environ: Mapping[str,str] | None = None, *, transport: str = "stdio") -> McpSettings`
- `ensure_loopback(host: str) -> str`
- `DatabaseAdapter(settings: McpSettings)` with `path(name)`, `available(name)`, `open(name)` context manager, `tables(name)`, `table_exists(name, table)`, `rows(name, sql, params=(), max_rows=None)`, `run_query(database, sql, limit=None, timeout_s=None, max_cell_chars=4000) -> dict`, `close_all()`.
- `text.py`: `tokenize_query(raw)`, `build_fts_query(terms, mode)`, `match_terms(text, terms)`, `snippet(text, terms, width=240)`, `parse_bound(value, end=False)`, `date_matches(value, since, until)`, `clip(text, max_chars)`.

Steps:
- [x] Add `mcp==2.4.1` dependency via `uv add`; create venv/dev deps for tests.
- [x] Write failing tests for settings resolution, loopback enforcement, read-only open/write denial, sensitive-table denial, PRAGMA/ATTACH/write/function denial, SQL timeout, row/cell caps, query tokenizer/FTS escaping/stopwords/snippet/date parsing.
- [x] Run tests, confirm failures; implement config/db/text; rerun green.
- [x] Commit.

### Task 2: Source search and recall service

**Files:**
- Create: `apps/orchestrator/app/mcp/sources.py`, `service.py`
- Create tests: `apps/orchestrator/tests/test_mcp_search.py`

**Interfaces:**
- `PotaetoService(adapter: DatabaseAdapter, settings: McpSettings)`
- `service.search(query, sources=None, since=None, until=None, limit=10, match="any") -> dict`
- `service.recall(query, sources=None, since=None, until=None, limit=8, max_chars=12000) -> dict`
- Source kinds: `journal, voice, chat, note, memory, movement, place, wearable_day, goal, work, paper, pattern`.
- Seed fixture covers every source + deleted/retracted/dismissed exclusions + chat adjacency.

Steps:
- [x] Write failing tests: FTS search across journal/messages/memories/works; LIKE/Python sources; weighted fusion ordering; source filter; `match="all"`; since/until; punctuation/stopword queries; deleted/retracted exclusion; recall context blocks (journal summary+transcript, voice transcript+note, chat ±2 window) and `max_chars` truncation; missing tables don't crash.
- [x] Run tests, confirm failures; implement sources + service; rerun green.
- [x] Commit.

### Task 3: Get, list, timeline, overview, query tools

**Files:**
- Modify: `apps/orchestrator/app/mcp/sources.py`, `service.py`
- Create tests: `apps/orchestrator/tests/test_mcp_records.py`

**Interfaces:**
- `service.get(id, kind=None, include=None, limit=200, max_chars=20000) -> dict`
- `service.list(source, since=None, until=None, limit=20, offset=0, status=None, kind=None, conversation_id=None, query=None) -> dict`
- `service.timeline(since=None, until=None, sources=None, limit=50, order="asc") -> dict`
- `service.overview() -> dict`
- `service.query(database="potaeto", sql="", limit=200) -> dict`

Steps:
- [x] Write failing tests for every source get/auto-detect/expansion, list filters/pagination/movement totals, timeline ordering/source filters, overview counts/latest/no secrets, query database switch and errors.
- [x] Implement; rerun green.
- [x] Commit.

### Task 4: MCP server, stdio and HTTP transports

**Files:**
- Create: `apps/orchestrator/app/mcp/server.py`, `stdio.py`, `http.py`
- Create tests: `apps/orchestrator/tests/test_mcp_server.py`

**Interfaces:**
- `build_server(settings: McpSettings, adapter: DatabaseAdapter | None = None) -> MCPServer`
- `create_http_app(settings: McpSettings, adapter: DatabaseAdapter | None = None) -> Starlette` (auth middleware, origin check, `/healthz`, `/mcp`).
- `python -m app.mcp.stdio`; `python -m app.mcp.http`; `python -m app.mcp.http --check` optional config check.
- HTTP auth: `Authorization: Bearer <token>` compare_digest; `/healthz` returns `{status, role, version, db_ok}`.

Steps:
- [x] Write failing tests: tool names/instructions/resources; stdio subprocess MCP client initialize/list/call; HTTP healthz/auth/origin/body-limit/MCP initialize-tools-call via Streamable HTTP; non-loopback refusal; stderr-only stdio.
- [x] Implement server/transports; rerun green.
- [x] Commit.

### Task 5: Deploy templates, runbook, benchmark script

**Files:**
- Create: `deploy/mcp/potaeto-mcp@.service`, `deploy/mcp/run-stdio.sh`, `deploy/mcp/rollout.sh`, `deploy/mcp/README.md`
- Create: `scripts/mcp_bench.py`
- Create tests: `tests/test_mcp_deploy_templates.py` (assert unit/script invariants, no secrets/PII, loopback/token/restart/rollback logic present)

Steps:
- [x] Write failing template/script invariant tests.
- [x] Implement templates/docs/benchmark (synthetic seeded DB benchmark; JSON output).
- [x] Run tests + benchmark; commit.

### Task 6: Live deployment, verification, security tests, benchmarks

**Files:** none tracked (host state only; reports summarized in `modules/mcp/docs/potaeto-mcp-verification.md` PII-safe)

Steps:
- [x] Review code; spawn parallel subagents for security, correctness, PII, deploy review; fix findings.
- [x] Install dedicated MCP venv + blue/red releases/instances/units on agent host; verify healthz/auth/loopback.
- [x] Install dedicated restricted SSH key + forced command; test shell denial + port forwarding denial + stdio handshake.
- [x] Live smoke via real DB; benchmark stdio/HTTP/search/recall/get/list/overview/query and concurrency; confirm prod core health unchanged.
- [x] Configure OpenCode global `mcp.servers.potaeto`; verify `opencode mcp list` connected and tool call via OpenCode; test `protocol` auto vs legacy if needed.
- [x] Run full test suite, PII scan, final code review; commit report; push branch; open PR; monitor CI; merge; deploy merged main build to agent host with backups + health verification; update agent-memory.
