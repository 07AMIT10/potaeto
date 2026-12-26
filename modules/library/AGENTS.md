# Library & Reading — Agent Guide

## Read order

1. Root `AGENTS.md`.
2. `docs/ARCHITECTURE.md` and `docs/PATTERNS.md`.
3. `modules/library/README.md`, then `DESIGN.md` and `PATTERNS.md`.
4. Code: `apps/orchestrator/app/modules/library/` (including `reading/` and
   `ingest/`), `src/modules/library/`, `src/app/library/`, and the native
   plugin `src-tauri/plugins/tauri-plugin-audiobook/`.

## Owned paths

- Backend: `apps/orchestrator/app/modules/library/`
- Backend tests: `apps/orchestrator/tests/test_library_*.py`,
  `apps/orchestrator/tests/test_reading_*.py`
- Frontend: `src/modules/library/`, `src/app/library/`
- Native: `src-tauri/plugins/tauri-plugin-audiobook/`
- Docs: `modules/library/` (`module.toml`, four docs, `docs/`)

## Declared dependencies

From `modules/library/module.toml`:

```toml
depends_on = []
frontend_depends_on = []
```

No module dependencies; kernel auth, DB, SSRF, scheduler flag, and module
system are used freely. Other modules depend on Library: `journal` backend
imports public `ticket_signer`, `MediaTicketError`, `local_media_response`
from `app.modules.library`; shell pages (`src/app/library/`, `src/app/chat/`)
compose frontend components. Keep `__all__` and the ticket contract stable.

## Common tasks

- **Change a `/v1/library` route:** put it in the matching `api*.py` router
  (gated via `lifecycle`), use `require_device`/`AuthContext` unless ticketed
  media/HLS, scope by user, and add tests in the matching suite.
- **Change playback/progress:** update `playback.py`, `repo_listening.py`, and
  `api.py`/`api_player.py`; preserve the trace append, stale-client guard,
  90 s heartbeat/60 s command TTL, and `no_active_player` behavior. Update
  `PlayerStore`/`PlayerProvider`/bridge tests for frontend changes.
- **Touch transcoding or ingest:** update `transcode.py`/`ingest/worker.py`,
  keep lease idempotency and blocked-on-missing-ffmpeg behavior, and inject
  `runner`/`probe_fn` in tests (never shell out to real ffmpeg). For reading
  sync, update `reading/{service,mapping,text,kindle,tokens}.py` and
  `api_reading.py`; keep the core side write-free, non-narrated chapters
  honest, tokens one-time, and files pruned.
- **Change native playback:** edit the Rust/Kotlin plugin and
  `src/modules/library/native/audiobook.ts`; web/desktop must keep working
  without Tauri.
- **Add a migration:** create
  `apps/orchestrator/app/modules/library/migrations/NNNN_description.sql`
  (additive, idempotent); never edit baseline `0013`/`0014`/`0017`/`0020`.
- **Wire UI metadata/overlays:** edit `modules/library/module.toml`, then run
  `python3 scripts/modules.py generate`; never hand-edit generated files.

## What not to touch

- Do not register routes/tools/overlays in `app/main.py`,
  `app/agent/factory.py`, `src/app/layout.tsx`, or generated files; do not
  deep-import `app.modules.library.*` from other modules.
- Do not add tools that import, scan, delete, or write a Kindle; do not expose
  media ticket tokens in logs. Do not weaken `LibraryPaths`, HLS file
  allowlists, SSRF checks, or reading-root containment.
- Do not write to owner scan folders or mutate Kindle files; do not log
  absolute filesystem paths (`/status` returns counts/free bytes only). Disabled
  media tickets mean 503, not unauthenticated media.

## Commands and definition of done

```bash
python3 scripts/modules.py test library
(cd apps/orchestrator && uv run --extra dev pytest -q tests/test_library_*.py tests/test_reading_*.py)
npx vitest run src/modules/library
npx tsc --noEmit
python3 scripts/check_boundaries.py
python3 scripts/modules.py check
bash scripts/check-pii.sh
(cd src-tauri && cargo check)   # when touching the native plugin
```

Done means: module backend and frontend tests pass, typecheck is clean,
boundary/catalog/PII checks pass, native host check passes if touched, and the
four docs match changed behavior, flags, routes, or schema. For docs-only
changes, skip code tests and formatters.
