# Wearables — Patterns

## Storage and ingest patterns

- **Validate before commit, atomically.** `WearablesStore` checks SHA-256,
  bounded gzip (never unbounded gunzip), NDJSON schema, line count, and path
  containment before writing a temp file (mode `0600`) and renaming. Reuse
  `SAFE_ID_RE`, `SAFE_STREAM_RE`, and `SHA256_HEX_RE`; never build paths from
  unvalidated input.
- **Idempotency is content-addressed and metadata-checked.** Exact chunk replays
  return `200 duplicate`; same id with a different hash/stream/sequence is
  `409`; same `(stream, sequence)` under another chunk id is `409`. Once a
  session is `completed`/`abandoned`, reject *new* chunks (`409`) but keep exact
  replays idempotent (lost acks are normal on a watch).
- **Stream uploads with caps.** Use the router's incremental `_read_body_capped`
  helper for chunk/audio bodies and the ASGI middleware for JSON; do not call
  `request.body()` for untrusted uploads. Keep the middleware exemptions for
  chunk PUT and `/audio` intact.
- **Never expose storage paths.** API responses use receipts (`rel_path` never
  serialized); `SessionOut`/`ChunkReceiptOut` are the wire boundary. Audio
  download resolves and re-checks containment under the store root.

## Analysis and rollup invariants

- **One fingerprint, one cache.** Cached analytics are only trusted when
  `chunk_fingerprint` matches current receipts/files. A stale cache is served
  with `stale: true, pending: true` while recomputing; never let a stale
  summary leak into `/overview` (overview checks `chunk_count`).
- **Single-flight compute.** Set `wearable_analysis_pending` before starting,
  clear it after; treat markers older than `PENDING_STALE_SEC` as crashed and
  reclaim. Concurrent callers coalesce onto one compute, and `complete`/`analyze`
  must not block the HTTP handler on long DSP.
- **Streaming only.** `processing.py` must iterate per chunk into bounded
  accumulators (`array('d')`, Welford/bucket helpers); never load all samples or
  series for a multi-hour session into memory. Corrupt/missing chunks are
  isolated and counted (`chunks_missing`/`chunks_failed`), not fatal.
- **Mergeable sums, not averaged averages.** Burst rollups store IBI sums in
  `merge_json`; daily HRV pools sums across pass-tier bursts. Never average
  per-burst RMSSDs, never let successive differences span bursts, and treat
  rows without a tier as legacy pass only for compatibility.
- **Wear and validity gates are hard.** Off-wrist epochs can never be sleep or
  sedentary/activity evidence; low coverage yields null aggregates; partial/
  invalid sleep stays labeled with its reason and never appears as validated.
  Keep algorithm parameters frozen in `body.py`/`processing.py`; bump algorithm
  versions when behavior changes.
- **Baseline migrations are frozen.** `0025`–`0034` are applied history. New
  columns/tables go in `apps/orchestrator/app/modules/wearables/migrations/`.
  SQLite table rebuilds (as in `0027`, `0030`, `0034`) are the pattern when
  changing CHECK constraints on legacy DBs; preserve legacy rows and safe
  defaults.
- **Nightly job is opt-in and idempotent.** Seeding is keyed by
  `wearables.daily.v1`; never overwrite operator edits; disabling the flag
  disables only that job. Memory upserts reuse
  `source="wearables_daily"` + `source_ref=user:date:tz` and skip unchanged text.

## Config patterns

- `CONFIG_SPEC` in `config.py` is the sole validator. `config.py` and watch
  `WatchConfig.kt` bounds must match (`WatchConfigSpecTest`); server scope keys
  never leave the server.
- Partial PUTs merge into stored overrides; validate both types/ranges and
  cross-field guardrails (`ConfigGuardrailError` → 422). Use optimistic
  `base_revision` and append-only history; rollback creates a new revision.
- Legacy `set_config` command validation delegates to the same spec; keep the
  legacy wake-hint subset in sync with `LEGACY_SET_CONFIG_KEYS`.
- Unknown future keys on the watch are ignored; wrong-typed values are
  rejected per key while base values stand; out-of-range values clamp.

## Security, privacy, and tools

- Every route uses `require_device`; scope every query by `ctx.user_id` and
  make foreign IDs indistinguishable from missing (`404`/`409` without detail).
- Do not echo raw GPS coordinates, manifests, series, or `body_json` in agent
  tools; cap days/weeks/limits and return the stable
  `{"ok": false, "error": ..., "message": ...}` envelope instead of raising.
- Keep read tools interactive-only (`include_wearables`); background registries
  get only the narrow `wearables_rollup` tool (`include_wearables_jobs`).
- **No exposing secrets or raw payloads:** transcription errors are
  path-redacted and length-capped; never persist filesystem paths, raw provider
  errors, tokens, or raw sensor dumps. API keys stay in untracked env config.
  Reference devices generically; commit no serials, MACs, private hosts/IPs,
  pairing codes, or captured payloads.

## Frontend and watch patterns

- Dashboard API client deduplicates in-flight GETs and supports `AbortSignal`;
  lazy-load uPlot (`next/dynamic`, `ssr: false`) and poll analysis only while a
  request is pending. Handle `202` stubs distinctly from full analyses
  (`isAnalysisPending`).
- Keep Next.js static-export constraints (client-only map/chart chunks, no
  server-only APIs). Config panel builds forms from `/config/spec` bounds and
  displays desired vs applied revision and ack status honestly.
- Watch code: no phone companion; upload only after pairing; `CollectionService`
  holds wake locks only as needed (eco mode uses transient locks); release
  `PARTIAL_WAKE_LOCK` and unregister listeners deterministically on stop;
  `UploadWorker` retries with backoff and deletes local chunks only after ack.
  Keep config parsing/clamping pure and unit-tested on the JVM.

## Testing practices

- Reuse pytest fixtures (`db`, `auth_headers`, `tmp_path`) and build chunk
  stores in temp dirs; test in-memory vs file-backed runtime differences.
- Cover: replay/conflict matrices, sealed-session rules, cursor/body caps,
  corrupt chunk isolation, streaming vs legacy golden parity, pooled HRV math,
  rollup overlap/stitch cases, config guardrails/history/rollback, audio chain
  ordering, transcription retry/reclaim, and tool output redaction.
- Frontend: Vitest + Testing Library co-located under `src/modules/wearables`;
  mock fetch/bridge and avoid fixed sleeps for async states.
