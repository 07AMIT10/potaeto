# Memory — Patterns

Module invariants, security rules, testing patterns, and pitfalls. Shared
repository patterns live in `docs/PATTERNS.md`.

## Invariants

- **Two sources of truth.** Markdown under `agent-memory` is canonical for
  content; SQLite is canonical for governance (status, validity, confirmation).
  Indexing refreshes content without overwriting user governance.
- **Only active, unexpired, non-deleted rows are retrievable.** Every retrieval
  path filters `deleted=0`, `status='active'`, and
  `valid_to IS NULL OR datetime(valid_to) > datetime('now')`; never let
  retracted or superseded content into search or briefings.
- **Scope isolation.** `global` retrieves global only; a project scope widens
  to `global` + that project. Do not cross project scopes.
- **Provenance is mandatory.** `add` rejects empty content/source. Untrusted
  sources (`web`, `tool`, `document`, `lens`, `external`, `telegram`, `email`)
  are capped at confidence `0.6` unless `user_confirmed=True`.
- **Tools never self-confirm.** `memory_add`/`memory_journal` always write
  `user_confirmed=False`; only the authenticated confirm route/UI promotes.
- **Restore is exact and bounded.** Retract saves `status_before_retract`,
  `valid_to_before_retract`, `retracted_at` and is idempotent. Restore accepts
  only `status='retracted'` with recorded prior state and reinstates both fields
  verbatim; expired/superseded memories stay unusable. Retract/restore update +
  audit share a transaction.
- **Supersede needs two different active memories.** The replacement gets
  `supersedes=old.id`; old becomes `superseded` with `valid_to=now`; non-active
  targets are rejected. Never delete history.
- **Audit every mutation** (`memory_add`, `memory_update`, `memory_supersede`,
  `memory_retract`, `memory_restore`, `memory_confirm`) via `audit_safely`.

## Security and privacy

- All HTTP routes require `require_device`. `restore` checks ownership and
  returns 404 for another user's id instead of confirming existence.
- `build_memory_graph` reads all non-deleted `memories` rows (not scoped by
  `ctx.user_id`) and on-disk `links.json`; treat it as a single-user,
  paired-device surface. Do not expose `links.json` paths or raw files.
- `sensitivity` is stored/returned metadata; no field-level redaction is
  enforced here. Do not treat it as access control.
- Tool search bodies are truncated to `SEARCH_CONTENT_CHAR_CAP = 1600`; full
  bodies require `memory_recall`. Never write credentials, raw personal data,
  or private-memory content into fixtures, tests, logs, or docs.

## Implementation patterns

- Service composes repository operations; HTTP and tools call the service
  (except `/search`, which uses `MemoryRepo.hybrid_search`). Keep governance in
  `MemoryService`, SQL in `MemoryRepo`.
- `Memory` is a frozen dataclass; update rows via `MemoryRepo.update`.
  `user_confirmed` is stored 0/1 and exposed as bool in API responses.
- Vector indexing is best-effort (failures log at debug, FTS still works); keep
  `hybrid_search`'s FTS fallback. Deterministic offline embeddings (feature
  hashing of tokens/bigrams/trigrams, L2-normalized) cover missing fastembed.
- The indexer skips unchanged files by SHA-256 `content_hash` and tombstones
  missing `.md` files instead of hard-deleting. Graph normalization maps unknown
  types to `observation` and unknown links to `references`; keep API types
  aligned with `src/lib/core/types.ts`.

## Testing patterns

- Backend tests use in-memory/temp SQLite fixtures (`db`, `client`,
  `paired_device`, `api_db`) with real migrations.
- Lifecycle regressions: retract active → restore active/retrievable; retract
  expired → stays expired/unretrievable; retract superseded → stays superseded;
  double-retract is a no-op.
- Indexer tests use `tmp_path` markdown trees; graph tests pass `links_path`
  explicitly instead of relying on the home-directory default. Embedding tests
  assert dimension 384, determinism, float32 round-trip, and RRF ranking.
- Frontend tests mock `CoreClient` and cover honest restore copy
  (`restoreMemoryMessage`) plus graph caps (`graphQuality` <640px,
  `maxGraphNodes` 300, disposal helpers).

## Pitfalls

- `MemoryRepo.hybrid_search` has `scope=None` by default (no scope filter);
  `MemoryService.hybrid_search` defaults to `global`. HTTP `/search` calls the
  repo without a scope, returning all of the user's scopes.
- Retracting an already-retracted memory must not overwrite prior state or
  timestamp; keep the early return. Rows retracted before migration 0009 have
  no prior state and correctly refuse restore with 409.
- `build_memory_graph` defaults to `~/agent-memory/graph/links.json` when no
  path/env is given; tests must pass an explicit path or isolate the env.
- Do not quietly widen confidence for untrusted sources on update/confirm
  paths; confirmation is the user's explicit signal.
