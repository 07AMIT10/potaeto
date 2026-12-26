# Potaeto Context MCP — Verification Report

**Date:** 2026-12-25
**Branch:** `feat/potaeto-mcp` (from `origin/main` `6e7cc19`)
**Spec:** `modules/mcp/docs/potaeto-mcp-design.md`
**Plan:** `modules/mcp/docs/potaeto-mcp-plan.md`

All identifiers and host references in this report are neutral. No operator data,
tokens, credentials, or private paths are included.

## 1. Automated tests

- New MCP test suite: `apps/orchestrator/.venv/bin/pytest tests/test_mcp_*.py -q`
  → **133 passed**.
  - `test_mcp_db.py`: read-only URI/query_only, sensitive-table and SQL authorizer
    denial (DDL/DML/PRAGMA/ATTACH/dangerous functions/CTEs), timeout interruption,
    row/cell caps, blob handling, multi-statement rejection, concurrent readers.
  - `test_mcp_text.py`: stopword/quote tokenization, FTS5 escaping, snippets,
    clipping, UTC date bounds and stored timestamp variants/epoch milliseconds.
  - `test_mcp_search.py`: unified search across journal/voice/chat/note/memory/
    movement/place/wearable_day/goal/work/paper/pattern; filters, dates,
    `match=all`, punctuation/empty queries, deletion/retraction/dismissal
    exclusions, recall context blocks, char budget, empty-DB degradation.
  - `test_mcp_records.py`: get auto-detection and per-source expansions; list,
    movement totals, timeline ordering, overview counts/no secrets, guarded SQL.
  - `test_mcp_server.py`: tool catalog/instructions/resources, real stdio MCP
    client subprocess handshake/list/call/error/resources, HTTP token/Origin/
    body-limit/healthz checks, full Streamable HTTP MCP client end-to-end.
  - `test_mcp_deploy_templates.py`: unit/script invariants, bash syntax, rollout
    symlink switch, health-failure restoration, rollback, no token leakage.
  - `test_mcp_bench.py`: benchmark script service and stdio smoke runs.
- Full orchestrator regression suite:
  `apps/orchestrator/.venv/bin/pytest -q` → **2516 passed, 6 skipped** (no failures).
- PII scan: `scripts/check-pii.sh` → clean before every commit (pre-commit hook).

## 2. Live deployment verification (agent host)

- Blue/red MCP services are **user-level systemd units** bound to loopback only:
  - blue `127.0.0.1:8020`, red `127.0.0.1:8021` (`ss` confirms no wildcard/LAN).
  - `GET /healthz` returned `200` `{"status":"ok",...,"db_ok":true}` for both.
  - Both run from immutable release symlinks (`blue`/`red`); the same read-only
    DatabaseAdapter opens the production SQLite files in `mode=ro`.
  - Dedicated MCP virtualenv and release tree are isolated from the core service.
- Rollout flow exercised live:
  1. Copied candidate release to `releases/<sha>`.
  2. `rollout.sh red <release>` switched the red symlink atomically, restarted
     `potaeto-mcp@red`, and passed `/healthz`.
  3. `rollout.sh red --rollback` restored the previous release and passed health;
     `rollout.sh red <release>` rolled forward again.
  4. `rollout.sh blue <release>` promoted the same release to blue and passed
     health; previous release pointer retained for rollback.
- Core and voice services stayed active/healthy throughout; no schema changes or
  core route changes were deployed with this feature.

## 3. Security verification

| Check | Result |
|---|---|
| Surface binding | `ss` shows only `127.0.0.1:8020` and `127.0.0.1:8021`; direct LAN connection refused |
| HTTP `/mcp` no token | `401` with `WWW-Authenticate: Bearer` |
| HTTP `/mcp` wrong token | `401` |
| HTTP `/mcp` disallowed `Origin` | `403` (default empty allowlist rejects all browser origins) |
| HTTP `/healthz` | `200`, only status/role/version/db_ok, no token/path/secret |
| SQL tool sensitive tables | `devices`, `users`, `settings`, `journal_settings`, `pairing_codes`, `client_operations`, `sync_changes` denied by authorizer |
| SQL tool metadata/functions | `sqlite_master`, `sqlite_sequence`, `dbstat`, table-valued `pragma_*`, writes/DDL/PRAGMA/ATTACH/dangerous functions denied; SQLite allocation limits (`SQLITE_LIMIT_LENGTH` etc.) block recursive-CTE OOM; timeout aborts runaway queries |
| HTTP healthz validation | Referenced `/healthz` requires valid loopback Host and any Origin must be allowlisted (403/421), cached briefly; no token/path leakage |
| Read-only DB | `open()` writes fail at SQLite layer; no write path in MCP code |
| SSH primary transport | Dedicated ed25519 key on developer workstation only; agent-host `authorized_keys` entry uses `restrict,command="<stdio-wrapper>"` |
| Forced-command shell denial | `ssh -i <mcp-key> agent-host id` produced no uid/shell output (only MCP stdio server) |
| Port-forwarding denial | Local forward attempt through the restricted key opened no reachable forwarded HTTP endpoint |
| Stdio stdout cleanliness | Real MCP stdio client handshake/tools/resources succeeded; diagnostics only on stderr |
| File permissions | Instance env files (containing per-role tokens), private key, and `authorized_keys` are mode 600; scripts 755 |
| Secret leakage | Tokens never printed in command output, logs, repo files, or this report; tests assert health/overview omit sensitive markers |

## 4. OpenCode integration

- Global OpenCode config (`mcp.servers.potaeto`) uses local stdio spawned by SSH
  with the dedicated restricted key (`cwd` fixed, `pool: true`).
- `opencode mcp list` reports `potaeto connected` with **7 tools** (`search`,
  `recall`, `get`, `list`, `timeline`, `overview`, `query`).
- The running OpenCode server reloaded configuration live, exposed the Code Mode
  namespace `tools.potaeto.*`, and injected the server instructions.
- Two fresh archived OpenCode sessions (`opencode run --archived --auto`) were
  run from a neutral directory:
  - overview prompt → model called `tools.potaeto.overview` and returned correct
    JSON counts.
  - “I told Potaeto about movement mapping…” prompt → model called
    `tools.potaeto.recall` first and returned the expected source count.
- Tool calls exercised directly through this OpenCode session's Code Mode:
  `overview`, `search`, `recall` succeeded with `role: blue`, `read_only: true`.

## 5. Benchmarks

### 5.1 Reproducible synthetic benchmark (`scripts/mcp_bench.py`)

Dataset (scale 1): 60 journal entries, 600 messages, 600 memories, 80 notes,
80 movement sessions (with samples), 40 wearable days, 10 works, 20 patterns,
100 episodes, 2 papers; sidecar telemetry/host/papers DBs.

Service mode (20 iterations, 3 warmup, local workstation):

| Operation | p50 ms | p95 ms |
|---|---:|---:|
| search_common | 20.52 | 22.07 |
| search_rare | 22.79 | 23.81 |
| recall_common | 32.65 | 41.36 |
| get_journal | 5.76 | 5.84 |
| get_movement (route) | 8.57 | 10.79 |
| list_movement | 1.76 | 1.90 |
| list_message | 3.09 | 3.38 |
| timeline_30d | 18.88 | 20.67 |
| overview | 51.30 | 54.66 |
| query_count | 1.25 | 1.39 |

Process max RSS (service): 42.9 MB.
Stdio subprocess mode: cold start 502.7 ms, tools/list 1.79 ms, 7 tools,
protocol negotiated `2025-11-25`, child RSS 73.7 MB; operation p95s 2.9–65.8 ms.
HTTP in-process mode: init 3.6 ms, tools/list 4.9 ms, RSS 107.5 MB,
12 concurrent recall calls 421.6 ms wall (p50 396.0 ms).

### 5.2 Live read-only benchmark (agent host, real DB, clean run)

HTTP blue (15 iterations, 2 warmup, via loopback; red similar):

| Operation | p50 ms | p95 ms |
|---|---:|---:|
| search_common | 49.64 | 54.36 |
| recall_common | 62.60 | 68.12 |
| get_journal | 15.34 | 18.38 |
| list_movement | 12.29 | 14.26 |
| timeline_7d | 28.78 | 29.77 |
| overview | 82.88 | 85.72 |
| query_count | 11.16 | 14.27 |

- SSH stdio (8 iterations): cold start **1042.9 ms**, tools/list 15.57 ms,
  7 tools; p50s 7–81 ms, p95s 8.4–84.1 ms.
- Red instance (5 iterations): p50s 9–82 ms, p95s 11–82 ms.

### 5.3 Concurrency fix and load impact

- Initial benchmark found a real issue: 12 concurrent MCP searches took **~9.2 s
  wall / ~8.9 s CPU** while a single call took ~69 ms. Root cause: SQLite
  read-only WAL connections opened/queried from many worker threads contended
  heavily (in-process 12 threads: 4.54 s CPU vs 0.36 s sequential).
- Fix: `DatabaseAdapter.open()` now serializes local reads with an `RLock`
  (commit `811168b`).
- After fix:
  - Local synthetic 12 concurrent searches: **266.7 ms wall / 0.30 s CPU**
    (was 541.7 ms wall / 3.58 s CPU).
  - Live HTTP blue 12 concurrent MCP sessions: **1133.0 ms wall** across the SSH
    tunnel (p50 1016.4 ms; 510.8 ms on an earlier clean run), well below
    serialized failure mode. Reproducible HTTP concurrency in-process: 421.6 ms
    wall for 12 recall calls.
  - Live agent-host local 12 concurrent searches on red: **793.1 ms wall**
    (single-CPU service quota; single call 40.8 ms).
  - Core `/v1/live` probed concurrently during 12 parallel MCP recall calls:
    **31/31 samples HTTP 200**, p50 **2.1 ms**, max **7.13 ms**.
- HTTP service memory: ~56 MB RSS per blue/red unit (limit 256 MB).
- Stdio SSH process cold start ~0.9–1.1 s; tools/list < 12 ms.

## 6. Review pipeline

Independent parallel review subagents were run on the branch covering:
security/adversarial SQL/HTTP, correctness/edge cases, deployment/PII/ops, and
retrieval UX. Findings were addressed before merge:

- **Security:** blocked `journal_settings`, raw SQLite metadata tables and
  table-valued pragmas; added SQLite per-connection allocation limits against
  recursive-CTE OOM; clamped response/query/id sizes and bounded expansions;
  added Host/Origin validation on `/healthz` and duplicate-header rejection;
  hardened systemd unit (`InaccessiblePaths`, `RestrictAddressFamilies`) and
  made `run-stdio.sh` ignore caller env overrides.
- **Correctness:** steep rank decay + source-diverse recall selection, memory/
  linked-note dedupe, strict char-budget enforcement for tiny budgets, adaptive
  item budget with deduplicated payload fields, source-intent browsing and
  aliases, user-timezone date bounds, list query/filter consistency, timeline
  direction-aware per-source queries and totals, retracted/deleted exclusions,
  FTS fallback for both match modes and hyphen/apostrophe consistency, missing-
  table guards, bounded expansion SQL, and `get` truncation signal.
- **Deployment/ops:** rollout locking, release-path/env-role/env-mode/port
  validation, unit active check, role+db_ok health assertion; strict settings
  validation, readable-DB `--check`, corrupt-DB clean tool errors; benchmark
  child-RSS/HTTP mode/schema fixes; CI workflow for MCP tests; runbook updates
  for linger/perms/absolute paths/reconnect/rotation/revocation.
- **UX:** expanded server instructions and tool descriptions (keywords not
  questions, source browsing, aliases, timezone semantics, resources),
  `potaeto://schema` resource, schema catalog, chat conversation titles,
  matching-field snippets, voice pending search, journal modality/prompt
  search, and `list` status/kind documentation.
- **PII scrub:** neutral synthetic fixture identifiers, coordinates and prompt
  text; branch history squashed before push so no live-derived strings remain
  in history.
