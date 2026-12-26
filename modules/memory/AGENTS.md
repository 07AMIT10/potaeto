# Memory — Agent Guide

Repository docs: [Architecture](../../docs/ARCHITECTURE.md) · [Patterns](../../docs/PATTERNS.md) · [Module guide](../../docs/MODULE_GUIDE.md) · [Module catalog](../../docs/MODULES.md).

## Read order

1. `modules/memory/README.md` — surfaces, APIs, concepts.
2. `modules/memory/DESIGN.md` — schema, flows, invariants, flags.
3. `modules/memory/PATTERNS.md` — invariants, security rules, pitfalls.
4. `modules/memory/AGENTS.md` (this file) — boundaries and recipes.
5. `modules/memory/docs/release-5-memory-plan.md` — retract/restore spec history.
6. Code: `service.py`, `repo.py`, `tools.py`, then `indexer.py`, `graph.py`,
   `executive.py`, `api.py`, `api_executive.py`, `embeddings.py`, `runtime.py`.

## Owned paths and declared dependencies

- Backend: `apps/orchestrator/app/modules/memory/`; frontend:
  `src/modules/memory/`, `src/app/memory/page.tsx`.
- Manifest/docs: `modules/memory/module.toml`, `modules/memory/*.md`,
  `modules/memory/docs/`.
- Tests: `apps/orchestrator/tests/test_memory*.py`, `test_vector_memory.py`,
  `test_executive_briefing.py`; `src/modules/memory/**/*.test.tsx`.
- Manifest deps: backend `depends_on = ["hardware"]`; frontend
  `frontend_depends_on = []`.

Import other modules only through their public root (`app.modules.<id>`) and
add a manifest/descriptor edge before adding a new module dependency. The
kernel consumes this module via `app.modules.memory` (context builder, agent
tools, workflows, sync, CLI, journal/wearables/papers) — keep exports stable.

## Common-task recipes

- **Lifecycle action:** service method + audit event in `service.py`, route in
  `api.py` with 404/409 mapping, `CoreClient`/types/UI update, lifecycle tests.
- **Retrieval leak:** enforce `deleted=0`, `status='active'`, validity, user,
  and scope filters in **both** `MemoryRepo.search` and
  `MemoryRepo.hybrid_search`, plus `MemoryService.search` and executive queries.
- **Indexer:** preserve governance on existing rows, update `content_hash`,
  keep tombstoning, test a `tmp_path` tree (active, retracted, deleted,
  malformed frontmatter).
- **New tool:** add a `MemoryTools` method, register in `as_tool_map`, require
  `source`, keep writes `user_confirmed=False` with capped search payloads.
  Tool allowlists live in `app/agent/`; coordinate exposure.
- **Graph:** update `graph.py`, `GraphNodeResponse`, and
  `src/lib/core/types.ts` together; pass explicit `links_path` in tests.
- **Schema:** existing tables live in frozen baseline migrations
  `app/db/migrations/0001/0003/0007/0009`. New SQL goes in
  `apps/orchestrator/app/modules/memory/migrations/NNNN_description.sql`
  (tracked in `module_migrations`); never edit applied migrations.

## Commands and tests

```bash
python3 scripts/modules.py test memory
python3 scripts/modules.py test memory --backend   # or --frontend
cd apps/orchestrator && uv run --extra dev pytest \
  tests/test_memory.py tests/test_vector_memory.py tests/test_memory_graph.py \
  tests/test_memory_evals.py tests/test_executive_briefing.py -q
npx vitest run src/modules/memory/components/MemoryGovernance.test.tsx \
  src/modules/memory/components/MemoryGraphView.test.tsx
cd apps/orchestrator && uv run python -m app.cli index-memory \
  --root <memory-root> --db <path-to-potaeto.db> --json
```

## What not to touch

- Applied baseline migrations, other modules' code/tables, generated catalog
  files (`src/lib/modules/catalog.generated.ts`, `docs/MODULES.md`), and kernel
  prompts/tool profiles unless the task owns them.
- Do not bypass `MemoryService` governance (no direct SQL writes to
  `memories`, no `user_confirmed=True` from agent tools), add network embedding
  calls, or make fastembed mandatory.
- Do not expose markdown/graph paths or private memory content in APIs, logs,
  tests, or docs; use neutral placeholders.

## Definition of done

- Focused backend/frontend tests pass; retrieval/lifecycle invariants hold for
  touched paths (retracted, superseded, expired, deleted, cross-scope).
- `python3 scripts/modules.py validate` and
  `python3 scripts/check_boundaries.py` pass; manifest/docs updated if a public
  surface or dependency changed.
- No PII, secrets, or private memory content in diffs or commit messages.
