# Context MCP — Patterns

## Implementation patterns

- **Read-only adapter first.** All database access goes through
  `DatabaseAdapter.open()` (`mode=ro` URI, `query_only=ON`, `busy_timeout=5000`)
  and the adapter's `RLock`. Never add a write statement, PRAGMA mutation, or
  second write-capable process; writes belong to the core API. Curated helpers
  use parameterized internal SQL; only `run_query` accepts caller SQL and must
  always pass through the authorizer, limits, timeout, and caps.
- **Deny-list maintenance is a security boundary.** If a new table is added to
  any Potaeto store and is sensitive (credentials, pairing, settings, sync
  internals), add it to `SENSITIVE_TABLES` in `db.py` and cover it in
  `test_mcp_db.py`/`test_mcp_records.py`. `schema`/`overview` must never list or
  count sensitive tables; metadata/virtual tables and `vec_*` stay excluded.
- **Source adapters degrade gracefully.** Each source owns explicit SQL and
  normalization in `sources.py`/`records.py`; check `has_table`/`source_available`
  and catch `sqlite3.Error` so older/partial DBs produce warnings/empty results,
  not 500s. Filter deleted/retracted/dismissed rows consistently with the
  curated tools. Keep `SUPPORTED_SOURCES`, `LIST_SOURCES`, `GET_KIND_ORDER`,
  aliases, and `overview` catalog in sync.
- **Bounded output.** `search`/`recall`/`get`/`list`/`timeline` clamp limits
  and enforce char budgets (`_cap_response`, `_enforce_recall_budget`); `query`
  enforces row/cell/statement/time caps. Never return unbounded JSON or raw
  blobs; add tests for truncation flags and tiny/empty budgets.
- **Safe text and dates.** Build FTS expressions only through
  `text.build_fts_query` (quoted terms/phrases, no raw FTS syntax); tokenize
  punctuation/filler safely. Treat date-only bounds in `POTAETO_USER_TZ`;
  parse all stored timestamp variants (`text.parse_stored_dt`/`date_matches`)
  including epoch milliseconds, and reject invalid bounds with `ValueError`.
- **Thin MCP handlers.** Handlers in `server.py` validate nothing beyond
  signatures; they call `PotaetoService` through `asyncio.to_thread`, map
  expected errors to `isError` results, and register tools read-only,
  non-destructive, idempotent, not open-world. Stdio logging goes to stderr
  only; stdout is protocol-only.
- **HTTP fail-closed middleware.** Host validation (single loopback Host with
  optional port), Origin validation (default reject all unless allowlisted),
  bearer auth via `hmac.compare_digest`, body limit, and `/healthz` all run in
  `SecurityMiddleware`; never add permissive CORS or wildcard listeners.
  `/healthz` exposes only `{status, role, version, db_ok}` and is cached briefly.
- **Blue/red deploy discipline.** Release trees are immutable; role symlinks
  switch atomically; health checks must match role and `db_ok:true` before
  recording success; failures restore the previous symlink. Env files stay
  `0600` and are parsed with `sed`-style key extraction—never sourced or printed.
  `run-stdio.sh` must scrub caller `POTAETO_*` variables and fix role/paths.

## Privacy and security rules

- Never log tokens, secrets, auth tables, or host/user identifiers; tokens live
  only in `0600` env files and enter the process via environment variables.
- Do not copy live-verification output, real personal data, private paths, or
  hostnames into repository docs/tests; use synthetic fixtures and neutral
  placeholders, and run `bash scripts/check-pii.sh`.
- Do not weaken SQL authorizer/function/table denies, row/cell/timeout caps,
  loopback enforcement, or request/response size limits to make a query work.

## Testing patterns and pitfalls

- Tests build a real migrated primary DB in a temp dir (`mcp_fixtures.py`),
  seed synthetic records for every source and sidecar stores, and exercise
  missing tables, deletion/retraction/dismissal filtering, mixed timestamp
  formats, aliases/intents, char budgets, and error mapping. `test_mcp_db.py`
  covers read-only enforcement, authorizer denials (DDL/DML/PRAGMA/ATTACH/
  dangerous functions/CTEs), limits, timeouts, blobs, and concurrent readers.
- `test_mcp_server.py` runs the real stdio subprocess handshake/tools/resources/
  errors and the HTTP app with bearer/Origin/Host/body-limit/health checks plus
  end-to-end Streamable HTTP MCP calls. `test_mcp_deploy_templates.py` asserts
  unit/script invariants, symlink switch/restore/rollback behavior, permissions,
  and no token leakage/PII. `test_mcp_bench.py` covers the synthetic benchmark.
- **Pitfalls:** raw SQL couples to other modules' tables—re-run MCP tests when
  core schema changes; `journal_fts` and `messages_fts`/`memories_fts`/`works_fts`
  are optional and may be absent; read contention is reduced by the adapter
  lock, so don't bypass it with new direct `sqlite3.connect` calls; remember
  `POTAETO_MCP_TOKEN` is required for HTTP and non-loopback hosts are rejected;
  keep `source_catalog`/overview counts tolerant of missing tables.
