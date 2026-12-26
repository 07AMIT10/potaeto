# Memory

Repository docs: [Architecture](../../docs/ARCHITECTURE.md) · [Patterns](../../docs/PATTERNS.md) · [Module guide](../../docs/MODULE_GUIDE.md) · [Module catalog](../../docs/MODULES.md).

Durable, governed long-term memory for Potaeto: provenance, validity windows,
supersession, retraction/restore, hybrid FTS + vector retrieval, markdown
memory-tree indexing, knowledge-graph assembly, agent memory tools, and
executive briefings/consolidation.

## What this module owns

- The `memories` lifecycle (`active`, `superseded`, `retracted`) and audit
  trail, plus soft deletion (`deleted=1`).
- Retrieval: FTS5 search with scope/validity filters, sqlite-vec hybrid search
  with Reciprocal Rank Fusion, and deterministic local embeddings.
- One-shot indexing of the `agent-memory` markdown tree
  (`POTAETO_MEMORY_DIR`) into SQLite, preserving governance across re-indexes.
- The unified knowledge graph (`GET /v1/memory/graph`) merging `links.json`
  with SQLite memory nodes.
- Executive briefings, candidate-memory clustering/consolidation, and
  transcript-driven memory gardening.
- Agent memory tools and the Memory governance UI.

## Surfaces and owned paths

- Backend: `apps/orchestrator/app/modules/memory/` (`api.py`,
  `api_executive.py`, `service.py`, `repo.py`, `tools.py`, `graph.py`,
  `indexer.py`, `embeddings.py`, `executive.py`, `runtime.py`, `module.py`).
- Frontend: `src/modules/memory/` and route `src/app/memory/page.tsx`.
- Manifest: `modules/memory/module.toml` (`id = "memory"`, `order = 10`,
  `depends_on = ["hardware"]`, `frontend_depends_on = []`).
- Docs/tests: `modules/memory/`; `apps/orchestrator/tests/test_memory*.py`,
  `test_vector_memory.py`, `test_executive_briefing.py`; co-located
  `*.test.tsx` under `src/modules/memory/components/`.

## Public API and types

### HTTP (`require_device`; prefixes `/v1/memory` and `/v1/executive`)

- `GET /v1/memory?status=&limit=` — list the user's memories (newest first;
  `limit` 1–500, default 100).
- `GET /v1/memory/search?q=&limit=&rrf_k=` — hybrid vector + FTS search
  (`limit` 1–50 default 10, `rrf_k` 1–100 default 60).
- `GET /v1/memory/graph` — nodes/links (`GraphNodeResponse.status`,
  `GraphLinkResponse.kind`).
- `POST /v1/memory/{id}/retract` — retract (idempotent; 404 if missing).
- `POST /v1/memory/{id}/restore` — reinstate prior lifecycle state (404
  missing/foreign, 409 if not restorable).
- `POST /v1/memory/{id}/supersede` — body `{"content": "..."}`; creates the
  replacement and marks the old row `superseded`.
- `POST /v1/memory/{id}/confirm` — set `user_confirmed=1`.
- `POST /v1/executive/briefing` (alias `/briefing/trigger`, `hours` 1–168),
  `/v1/executive/consolidate` (`cluster_threshold`, `merger_threshold`,
  `limit`), and `/v1/executive/gardening/trigger` (`conversation_id`, `limit`,
  `dry_run`) — all require `require_device`.

### Agent tools (`MemoryTools.as_tool_map`)

`memory_search`, `memory_recall`, `memory_add`, `memory_update`,
`memory_supersede`, `memory_retract`, `memory_journal`. Search results cap
body text at 1,600 characters and point to `memory_recall`; writes require a
`source` and always store `user_confirmed=False`.

### Python public root (`app.modules.memory`)

`MemoryService`, `MemoryRepo`, `Memory`, `MemoryIndexer`, `MemoryTools`,
`ExecutiveService`, `EMBEDDING_DIM` (384), `generate_embedding`,
`serialize_float32`, `deserialize_float32`, `cosine_similarity`. The
descriptor in `module.py` mounts both routers, contributes tools with
`ModuleToolContext.memory_scope`, and runs the indexer task on startup.

### Frontend API

`CoreClient` (`src/lib/core/client.ts`): `getMemories`, `getMemoryGraph`,
`retractMemory`, `restoreMemory`, `supersedeMemory`, `confirmMemory`. Types
(`src/lib/core/types.ts`): `MemoryItem`, `MemoryStatus`, `RestoreMemoryResult`,
`GraphNode`, `GraphLink`, `MemoryGraphData`. `restoreMemoryMessage`
(`src/lib/core/memory-restore.ts`) explains whether a restored memory is live
again. Components: `MemoryGovernance` (filters, confirm/supersede/retract/
restore, status messages) and `MemoryGraphView` (3D WebGL + 2D canvas, search,
legend, node inspector, retract/restore, phone render caps).

## Key concepts

- **Governance lives in SQLite; content can come from markdown.** Markdown is
  canonical for content; SQLite owns status/validity/confirmation and indexing
  never resurrects retracted or superseded rows.
- **Retrieval is fail-safe.** Only `deleted=0`, `status='active'`, unexpired
  rows in the requested scope are returned. A project scope widens to `global`
  + that project; `global` sees global only.
- **Untrusted provenance is capped.** Web/tool/document/lens/external/
  telegram/email sources are capped at confidence 0.6 until user confirmation.
- **Restore is honest.** Retracting stores prior status/`valid_to`; restore
  reinstates them verbatim (expired stays expired, superseded stays superseded).
- **Degrades offline.** Embeddings use optional fastembed or a deterministic
  feature-hashed 384-d vector; hybrid search falls back to FTS on failures.

## Commands and tests

```bash
python3 scripts/modules.py test memory            # backend + frontend tests
python3 scripts/modules.py test memory --backend
python3 scripts/modules.py test memory --frontend
cd apps/orchestrator && uv run --extra dev pytest tests/test_memory.py -q
cd apps/orchestrator && uv run --extra dev pytest tests/test_vector_memory.py -q
npx vitest run src/modules/memory/components/MemoryGovernance.test.tsx
```

Index the markdown tree manually from the CLI:

```bash
cd apps/orchestrator && uv run python -m app.cli index-memory \
  --root <memory-root> --db <path-to-potaeto.db>
```

## Docs

- [DESIGN.md](DESIGN.md) — architecture, schema/migrations, flows, API contract, flags.
- [PATTERNS.md](PATTERNS.md) — module invariants, privacy/security rules, pitfalls, tests.
- [AGENTS.md](AGENTS.md) — read order, owned paths, recipes, commands, boundaries.
- [docs/release-5-memory-plan.md](docs/release-5-memory-plan.md) — retract/restore
  lifecycle implementation plan and regression checklist.

> Files under `docs/` are dated historical designs/specs/plans for this module; many retain pre-module paths (for example `app/...` or `src/lib/...`). Treat the current code, this README, and `DESIGN.md` as authoritative; use dated files for rationale, invariants, and rollout history.
