# Memory — Design

## Architecture

| Layer | File(s) | Responsibility |
|---|---|---|
| HTTP | `api.py`, `api_executive.py` | `/v1/memory` and `/v1/executive` routers; Pydantic models; maps service errors to HTTP codes. |
| Service | `service.py` | Governance writes (`add`, `update`, `supersede`, `retract`, `restore`, `confirm`), scoped retrieval, audit calls. |
| Repository | `repo.py` | SQL over `memories`, `memories_fts`/`fts_memories`, `vec_memories`; `Memory` dataclass; vector indexing/backfill; RRF hybrid search. |
| Embeddings | `embeddings.py` | Optional `fastembed` (`BAAI/bge-small-en-v1.5`) or deterministic feature-hashed 384-d fallback; float32 serialization; cosine similarity. |
| Indexer | `indexer.py` | Parses frontmatter/body markdown nodes, hashes raw files, upserts content-only, tombstones deleted files. |
| Graph | `graph.py` | Normalizes node/link types and merges `links.json` + SQLite memories into a node/link graph. |
| Executive | `executive.py` | Morning briefing composition, candidate clustering/consolidation, transcript gardening heuristics. |
| Tools | `tools.py` | Seven agent tool callables wrapping `MemoryService`; always writes unconfirmed candidates. |
| Runtime | `runtime.py`, `module.py` | Descriptor + startup/shutdown for the background one-shot markdown indexer. |

Kernel/peer touchpoints: `agent/context.py` searches memories for the system
prompt via `MemoryService.search(..., scope=memory_scope)`; `agent/loop.py`,
`factory.py`, and `workflows/steps.py` use `MemoryTools` / `MemoryAddStep`;
`modules/journal`, `wearables`, and `papers` call `MemoryService`;
`db/repositories/sync.py` pushes memories via `MemoryRepo`; `db/connection.py`
loads sqlite-vec and backfills vectors at connect; `cli.py` exposes
`index-memory`.

## Data model and migrations

Schema is in the frozen baseline at `apps/orchestrator/app/db/migrations/`
(no module-local migrations directory exists today):

- `0001_initial.sql` — `memories`: `id` PK, `user_id`, `entity_id`, `kind`,
  `content`, `source`, `source_ref`, `confidence`, `sensitivity`, `scope`,
  `status` (default `active`), `valid_from`, `valid_to`, `supersedes`,
  `user_confirmed` (0/1), `created_at`, `updated_at`, `rev`, `deleted`; index
  `idx_memories_user_status`. Also `memory_edges` (`from_id`, `to_id`, `kind`)
  and external-content `memories_fts` FTS5 + insert/delete/update triggers.
- `0003_memory_index.sql` — adds `content_hash` (raw-file SHA-256).
- `0007_vector_memory.sql` — `vec_memories` (`vec0`, `embedding float[384]`)
  keyed by `memories.rowid`, plus `fts_memories` FTS5 mirror/triggers used by
  hybrid search; sqlite-vec is loaded by `app.db.connection`.
- `0009_memory_retract_state.sql` — adds `status_before_retract`,
  `valid_to_before_retract`, `retracted_at`; index `idx_memories_status`.

`MemoryRepo` owns writes and vectors: create inserts + embeds; content updates
or un-deleting re-embed; soft-delete removes the vector. `Memory` exposes
`body` as an alias of `content` and tolerates dynamic `rrf_score` on hybrid
results.

## Flows and invariants

### Governance writes (`MemoryService`)

- `add` requires non-empty `source` and `content`; clamps confidence to
  `[0, 1]`; unconfirmed rows from `UNTRUSTED_SOURCES` (`web`, `tool`,
  `document`, `lens`, `external`, `telegram`, `email`) are capped at `0.6`.
  Accepts `title`/`body` or `content`, and numeric `valid_to` epoch seconds.
  Audits `memory_add`.
- `update` corrects `content`/`confidence` in place after `recall`; audits
  `memory_update`. `confirm` sets `user_confirmed=1`; audits `memory_confirm`.
- `supersede` links an active `new_id` or creates a new active memory from
  old metadata (`user_confirmed=True`), sets old `status='superseded'` and
  `valid_to=now`, and `new.supersedes=old.id`; self-supersede/non-active
  targets raise `ValueError`. Update + audit (`memory_supersede`) share one
  `write_transaction`.
- `retract` is a no-op if already `retracted` (preserving prior state and
  timestamp). Otherwise it saves prior `status`/`valid_to`, `retracted_at=now`,
  sets `status='retracted'`/`valid_to=now`, and audits `memory_retract` in the
  same transaction.
- `restore` requires `status='retracted'` with recorded prior state
  (`ValueError` → 409); reinstates prior status/`valid_to`, clears the retract
  fields, and audits `memory_restore` in the same transaction.
- Audits go through `audit_safely` so a broken audit sink does not lose data.

### Retrieval

- `MemoryService.search` returns only active, `deleted=0`, unexpired rows for
  the user in `scope` (`global` → global only; project scope → global +
  project). It builds an OR-of-prefixes FTS query (`fts_any_query`); when no
  token matches (or stopwords/empty), it falls back to the most recent active
  memories in scope ordered by `updated_at`, confidence, rowid.
- `MemoryRepo.search` is FTS-only with the same active/deleted/validity
  filters.
- `MemoryRepo.hybrid_search` fuses vector KNN and FTS candidates with RRF
  `1/(rrf_k+rank_vec) + 1/(rrf_k+rank_fts)` over `max(top_k*4, 25)`
  candidates, applying active/deleted/validity, user/entity, and scope filters
  (project scope widens to global + project). It falls back to
  `MemoryRepo.search` on embedding, vector-table, or SQL errors.
- HTTP `/v1/memory/search` calls `MemoryRepo.hybrid_search` with the
  authenticated `user_id` and no scope (all scopes for that user);
  `MemoryService.hybrid_search` defaults to `scope="global"`.

### Markdown indexer and graph

- `runtime.startup` starts a one-shot background `MemoryIndexer.reindex` when
  `settings.memory_dir` is set and exists; `shutdown` waits up to 30s shielded.
  Without `POTAETO_MEMORY_DIR` nothing runs.
- `reindex` walks non-hidden `*.md`, parses YAML-subset frontmatter
  (`parse_frontmatter`), requires `id`, maps confidence labels
  (`measured=0.95`, `corroborated=0.85`, `estimated=0.6`, `fabricated=0.2`,
  default 0.5), maps project `_global` → `scope="global"` else
  `project:<project>`, and writes as `u_local`. SHA-256 `content_hash` skips
  unchanged files. On existing rows, content refreshes but non-active
  governance (`status`, `user_confirmed`) is not resurrected; missing files
  with `.md` `source_ref` become `deleted=1, status='inactive'`.
- `build_memory_graph` ingests nodes/edges from `links.json` (explicit
  `links_path`, `AGENT_MEMORY_PATH` env, or `~/agent-memory/graph/links.json`)
  plus all non-deleted SQLite memories, adds `supersedes` edges, synthesizes
  missing endpoints, normalizes node types (7 values) and link kinds (6
  values), carries memory `status`, and computes degree. Missing/corrupt JSON
  logs a warning and degrades to SQLite-only.

### Executive service

- Morning briefing: combines `MonitorTools.system_health`, optional hardware
  bridge `latest_telemetry`, pending approvals (`ApprovalRepo.list_pending`),
  enabled jobs (`JobRepo.list(enabled=True)`), and active memories with
  confidence ≥ 0.7 created/updated in the window (`user_id` or `u_local`),
  rendering markdown plus structured fields.
- Consolidation: loads active unconfirmed candidates for the user/window,
  computes embeddings + pairwise cosine similarity, connected components at
  `cluster_threshold` (default 0.65), heuristic contradictions
  (`negation_opposition`, `divergent_values`), and merger proposals at
  `merger_threshold` (default 0.85). Read-only report.
- Gardening: scans messages by keyword heuristics for decisions/facts/
  observations (or synthesizes a topic observation), skips exact-content
  duplicates, creates unconfirmed `source="gardener"` memories unless
  `dry_run`, then runs consolidation.

## API contract summary

All endpoints require `require_device`. `GET /v1/memory` and `/search` scope by
`ctx.user_id`; `restore` returns 404 for missing/foreign memories (IDOR-safe)
and 409 for non-retracted/legacy rows; `retract`/`confirm`/`supersede` return
404/400 for missing/invalid targets. Responses are the Pydantic models in
`api.py` / `api_executive.py` (`MemoryResponse` includes `rrf_score` when
present). Executive responses return markdown + structured lists/counts.

## Flags, settings, degradation

- `POTAETO_MEMORY_DIR` enables the startup one-shot markdown indexer.
- `POTAETO_MEMORY_SCOPE` sets the default retrieval scope (project scope in
  `app/config.py`; `global` means global-only), passed to `MemoryTools` and
  `ContextBuilder`.
- `AGENT_MEMORY_PATH` optionally points the graph builder at the memory tree
  or `links.json`.
- No dedicated kill switch: routes/tools exist while mounted (profile
  allowlists can narrow tools).
- Degrades safely: fastembed absent → deterministic local embeddings;
  sqlite-vec/vector table missing or error → FTS fallback; missing markdown
  tree → no indexer; missing/invalid graph JSON → SQLite graph.

## Dependencies and sidecars

Declared backend dependency: `hardware` (optional bridge telemetry; system
vitals via `app.tools.monitor`); no frontend module dependency. External/
optional: `sqlite-vec` + `vec_memories`, optional `fastembed`, markdown memory
tree on disk, audit log table, `~/agent-memory/graph/links.json` (or
`AGENT_MEMORY_PATH`). No network calls are made for embeddings or retrieval.
