# Potaeto Context MCP — Design

**Date:** 2026-12-25
**Status:** Approved for implementation (operator directive: build, test, deploy autonomously)
**Scope:** A read-only MCP server in the Potaeto orchestrator repository that exposes the
operator's Potaeto personal-data context to an OpenCode client on a separate developer host,
plus a blue/red loopback deployment model and a dedicated SSH trust boundary.

## 1. Intent and why

When the operator tells OpenCode "I told Potaeto about X", OpenCode must be able to find and
read every relevant Potaeto record — journal entries and transcripts, watch voice notes and
their transcriptions, chats, notes, memories (including indexed agent memory), movement
sessions and places, wearable days, goals, reading/library state, papers, patterns, and
telemetry/host data — with as little ceremony as one tool call.

The server is a **dev-tool context MCP**, not a second control plane:

- **Read-only.** Every database connection is opened read-only and the SQL tool is restricted
  by an authorizer. The MCP process has no write path to Potaeto state.
- **One query in, relevant context out.** A single `recall` call searches all sources, ranks
  and fuses hits, adds conversational context for chat hits, and returns a bounded context pack
  with stable ids so the client can cite records or fetch full detail.
- **Complete coverage with escape hatch.** Curated tools cover every first-class source; a
  read-only `query` tool gives exact SQL access to allowlisted tables in the four Potaeto
  SQLite stores for cases curated tools do not cover.
- **Local-only by construction.** The primary OpenCode transport is stdio launched over SSH
  with a dedicated key restricted to a forced command. The HTTP transport, used for the
  blue/red deployment, binds `127.0.0.1` only, requires a bearer token, and rejects any
  unapproved `Origin`.

## 2. Goals, non-goals, anti-goals

**Goals**

- Unified ranked search plus `recall` across every Potaeto data surface.
- Exact record retrieval by id with source-aware expansions (transcripts, summaries, chat
  windows, movement routes, wearable days/sessions, goal milestones, work progress, paper
  metadata, pattern episodes).
- Chronological `timeline`, per-source `list`, `overview` inventory/health, and bounded
  read-only SQL.
- MCP protocol compliance via the official Python SDK `mcp==2.4.1` (`MCPServer`), over stdio
  and Streamable HTTP, working with OpenCode V2.
- Blue/red deployment on the agent host sharing the same database through a read-only adapter,
  with atomic promotion and rollback.
- Strong local security: no LAN/public listener, dedicated restricted SSH key, bearer token
  for HTTP, Origin validation, sensitive tables blocked, query/size/time limits.

**Non-goals**

- Writing, deleting, or mutating Potaeto data from MCP (the HTTP API remains the write path).
- Streaming raw audio/video/PDF bytes through MCP; text transcripts and metadata are returned.
- Replacing Potaeto's core API, scheduler, voice worker, or web UI.
- Remote multi-user access or cloud deployment.

**Anti-goals**

- Any listener on `0.0.0.0` or through Caddy/Cloudflare.
- Exposing credential hashes, pairing codes, token tables, settings, or auth internals.
- Returning unbounded result sets or letting SQL run without a timeout/row cap.
- Running a second write-capable Potaeto core against the production database.
- Copying operator data or host identifiers into the repository, PR, docs, or logs.

## 3. Constraints and decisions

| Area | Decision |
|---|---|
| Language | Python 3.11+ (agent host venv is 3.12; repo requires >=3.11) |
| SDK | `mcp==2.4.1`, `MCPServer`, stdio + Streamable HTTP (`json_response=True`) |
| DB access | Read-only SQLite URI (`mode=ro`), `PRAGMA query_only=ON`, `busy_timeout`, `set_authorizer`, `set_progress_handler` |
| Stores | `potaeto.db` (primary), `telemetry.db`, `host.db`, `papers.db` (resolved beside the primary DB unless env overrides) |
| Primary transport | OpenCode local MCP: `ssh -i <dedicated-key> agent-host` → forced command → blue stdio wrapper |
| Secondary transport | Loopback Streamable HTTP `127.0.0.1:8020` (blue) / `8021` (red), bearer token + Origin rejection |
| Server name / tools | OpenCode server name `potaeto`; MCP tools `search`, `recall`, `get`, `list`, `timeline`, `overview`, `query` |
| Deployment | Separate `~/potaeto-mcp` tree and dedicated venv; `blue`/`red` symlinks to immutable releases; test red, promote to blue |
| Prod safety | No changes to core routes or DB schema; red/blue only read; final main deploy backed up and health-checked |
| Repo hygiene | PII-safe docs and fixtures only; `scripts/check-pii.sh` clean; GitHub noreply commit metadata |

## 4. Architecture

```
OpenCode (developer host)
  │  stdio over SSH (dedicated restricted key → forced command)
  ▼
potaeto-mcp blue stdio wrapper ──┐
                                 ├── app.mcp package (read-only)
OpenCode/tunnel ── HTTP :8020 ───┤     ├── MCPServer + tool handlers
(blue, bearer, loopback)         │     ├── service layer (search/recall/get/list/timeline/overview/query)
HTTP :8021 (red, bearer, loopback)     ├── source adapters / formatters
                                 │     └── read-only DatabaseAdapter
                                 ▼
       potaeto.db · telemetry.db · host.db · papers.db (SQLite WAL, shared read-only)
                                 ▲
                 Potaeto core/voice (existing single writer, untouched)
```

### 4.1 Package layout (`apps/orchestrator/app/mcp/`)

- `config.py` — `McpSettings` from env: DB paths, role (`blue`/`red`/`local`), host/port,
  bearer token, allowed origins, query timeout, row cap. Enforces loopback host in HTTP mode.
- `db.py` — `DatabaseAdapter`: lazily opens read-only SQLite connections; table existence
  cache; `query()` with authorizer, progress-handler timeout, row cap, cell cap; per-database
  table allow/deny lists. Sensitive tables (`devices`, `users`, `settings`, `pairing_codes`,
  `client_operations`, `sync_changes`) are always denied.
- `text.py` — query tokenization, safe FTS5 query builder (quotes prefix terms, strips
  syntax), snippet extraction, date/time parsing (ISO dates, UTC day bounds), char budgeting.
- `sources.py` — per-source search/retrieve/list/summarize functions with explicit SQL and
  defensive schema checks. All sources return normalized hit/item dicts.
- `service.py` — `PotaetoService`: `search`, `recall`, `get`, `list`, `timeline`, `overview`,
  `query`. Pure synchronous work; MCP handlers call it in `asyncio.to_thread`.
- `server.py` — builds `MCPServer` with instructions and tool decorators; thin validation and
  error mapping to `isError` content; resources `potaeto://overview` and `potaeto://sources`.
- `http.py` — ASGI wrapper adding bearer auth, Origin rejection, body limit, `/healthz`;
  uvicorn runner on loopback.
- `stdio.py` — stdio entrypoint with stderr logging only.

### 4.2 Tool contracts

- **`search(query, sources?, since?, until?, limit=10, match="any"|"all")`**
  Compact ranked hits: `{source, id, title, date, score, snippet, meta?}`. FTS5 for
  journal/messages/memories/works, normalized LIKE/Python scoring for smaller/structured
  sources (`voice`, `note`, `movement`, `place`, `wearable_day`, `goal`, `paper`, `pattern`).
  Reciprocal-rank fusion across sources with source weights. Default excludes deleted,
  dismissed movement, and retracted memories.
- **`recall(query, sources?, since?, until?, limit=8, max_chars=12000)`**
  Ranked context pack. Each match includes source-specific context: journal summary + transcript
  excerpts, voice-note transcript + linked note, chat hit with ±2 neighbor messages, note
  quote/body/tags, memory content + source/source_ref, movement stats/place/note, wearable day
  metrics, goal details, work progress, paper abstract, pattern notes. Respects total char
  budget and marks truncation. This is the default first call for "I told Potaeto…".
- **`get(id, kind?, include?, limit=200, max_chars=20000)`**
  Auto-detects source by lookup across indexed tables when `kind` omitted. Returns full record
  with source expansions. Expensive/nested data is summarized or opt-in (`include=["route"]`).
- **`list(source, ...)`**
  Source enum: `journal, voice, chat, message, note, memory, movement, place, wearable_day,
  wearable, goal, work, paper, pattern, episode, job`. Supports `since`, `until`, `limit`,
  `offset`, `status`, `kind`, `conversation_id`, `query` where relevant. Movement returns
  filtered totals; wearable_day lists dates; chat lists conversations.
- **`timeline(since?, until?, sources?, limit=50, order="asc"|"desc")`**
  Unified chronological events across text/activity sources with compact titles/snippets.
- **`overview()`**
  Read-only inventory: role/version/schema, configured timezone and local/UTC time,
  per-source counts, latest timestamp, transcript status counts, DB readability; no sensitive
  tables or secrets. `potaeto://schema` lists allowlisted table/column metadata.
- **`query(database="potaeto"|"telemetry"|"host"|"papers", sql, limit=200)`**
  Single read-only SELECT/WITH/EXPLAIN over allowlisted tables; authorizer denies writes,
  PRAGMAs, ATTACH, transactions, dangerous functions, sensitive tables (including
  `journal_settings`), and raw metadata tables (`sqlite_master`, `dbstat`, `sqlite_sequence`,
  table-valued PRAGMA functions); SQLite per-connection allocation limits, timeout, and
  row/cell caps bound resources; returns columns, rows, row_count, truncated flag.
  Schema discovery is exposed through the `potaeto://schema` resource.

### 4.3 Search/recall behavior

1. Normalize query: split quoted phrases and terms; drop pure punctuation; cap terms (16);
   build FTS5 expression with quoted terms (`"term"*` prefix) joined by `AND` or `OR`;
   fall back to substring scoring when FTS is unavailable or returns nothing.
2. Query each requested source with date filters, deleted/retracted filtering, and a per-source
   candidate cap, ignoring a missing table (warning in meta, no crash).
3. Score/fuse per-source ranked hits with steep rank decay (`weight / rank^0.7`) and source
   weights so top hits from structured sources survive crowding; dedupe by `(source, id)`;
   include score, matched source and per-source match counts.
4. `search` returns compact snippets; `recall` selects the best hit per matched source first
   (then round-robin under per-source/chat-conversation caps), dedupes journal-derived
   memories and linked notes, expands context with an adaptive char budget, and enforces
   `max_chars` even for tiny budgets, reporting `truncated`, `source_counts`, `shown_counts`,
   `browsed_sources` and `next_calls`. Source-intent-only queries browse the named source;
   explicit source aliases (reading/library/books→work, messages→chat) are accepted.
5. `match="all"` switches FTS join to AND and post-filters LIKE sources to require all terms.

### 4.4 Security model

- **Transport isolation (primary):** OpenCode runs `ssh -i ~/.ssh/<dedicated-key> -T
  agent-host`. The agent host `authorized_keys` entry uses `restrict,command="<stdio-wrapper>"`
  so that key cannot open a shell or forward ports; it can only run the read-only stdio
  wrapper. The wrapper ignores caller `POTAETO_*` environment overrides and execs the active
  blue release with fixed role/data paths. No TCP port is opened for this path.
- **HTTP isolation (blue/red):** bind only `127.0.0.1` (config rejects non-loopback); require
  `Authorization: Bearer <token>` with `hmac.compare_digest`; validate Host (reject unknown or
  duplicate Host with 421) and reject any request carrying an `Origin` not on the allowlist
  (default empty → all browser origins rejected) on every path including `/healthz`; enforce
  request body limit (256 KiB); `/healthz` exposes only status/role/version/db_ok and is
  cached briefly. Rollout health checks require matching role and `db_ok:true`. Tokens live
  in 0600 instance env files and are never logged; service unit hides `.ssh` and instance env
  files via `InaccessiblePaths`.
- **Data isolation:** read-only DB connections; authorizer allows only SELECT/READ/FUNCTION
  (deny list for dangerous functions) and blocks sensitive tables; no filesystem paths beyond
  known media metadata; tool responses cap chars/rows; SQL timeout 2s; no shell execution.
- **Privacy:** repository docs/fixtures use neutral placeholders; PII scan before
  commit; live verification outputs are not copied into repo. Sensitive tables are excluded
  even from `overview`/`list`.

### 4.5 Blue/red deployment

- Agent host layout: `~/potaeto-mcp/{releases/<sha>/app, blue -> releases/<prod>,
  red -> releases/<candidate>, bin/run-stdio.sh, instances/{blue,red}.env, venv/}`.
- Both instances run the same read-only `app.mcp.http` against the same data files through the
  DB adapter; `POTAETO_MCP_ROLE` and port differ (`blue=8020`, `red=8021`). No write or
  scheduler side effects exist.
- `deploy/mcp/potaeto-mcp@.service` systemd user unit template; `deploy/mcp/rollout.sh`
  atomically switches a role symlink, restarts the unit, polls `/healthz`, and restores the
  previous symlink on failure. Runbook documents candidate test on red, promotion to blue,
  rollback, and SSH key setup.
- The OpenCode stdio wrapper always resolves the `blue` symlink, so promoting blue updates
  both transports; existing sessions keep their process until reconnect.

### 4.6 Performance targets

- stdio cold handshake (SSH + Python import + initialize) ≤ 2.5 s; warm tool list ≤ 50 ms.
- `search`/`recall` p95 ≤ 200 ms over the live dataset; `get`/`list`/`overview` p95 ≤ 150 ms;
  `query` bounded ≤ timeout (2 s).
- Memory RSS per stdio process ≤ 120 MB; HTTP service ≤ 150 MB.
- Zero measurable impact on prod core (`/v1/live` stays 200 and latency stable under load).

## 5. Verification strategy

- **TDD unit tests** (`apps/orchestrator/tests/test_mcp_*.py`): temporary migrated SQLite DB
  seeded with one or more records per source; tests for tokenizer/FTS escaping, search/recall
  ranking and filters, get auto-detect and expansions, list/timeline/overview, missing tables,
  query allowlist/redaction/limits/timeout/read-only enforcement.
- **MCP integration tests:** in-process stdio MCP client handshake/list/call; HTTP app with
  bearer/Origin/body-limit/health checks and Streamable HTTP MCP client calls.
- **Live verification on agent host:** deploy candidate to red, start blue/red, verify loopback
  binding and auth from developer host via SSH tunnel; test forced-command key and shell
  denial; run real-data smoke (search/recall/get/list/overview/query) and benchmarks; load test
  while confirming prod `/v1/live` stays healthy.
- **Review pipeline:** parallel subagent reviews (security/red-team, correctness/edge cases,
  PII/repo hygiene, deployment/ops), fix findings, rerun tests, PII scan, PR, CI, merge, final
  main deploy with pre-deploy backup and health verification.
