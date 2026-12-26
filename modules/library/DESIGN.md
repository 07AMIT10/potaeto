# Library & Reading — Design

## Purpose

Library owns audiobook ingestion, storage, playback delivery, listening
progress, bookmarks, remote player control, and Kindle ↔ audiobook reading
sync. It is the only writer of its tables. Other modules use its public root
(for example journal uses media tickets and local media responses).

## Architecture

`module.toml` declares `order = 25`, no backend or frontend module
dependencies.

`api*.py` (library) and `api_reading.py` (reading) are thin routers over
`repo*.py` repositories and services (`probe`, `scan`, `upload`, `transcode`,
`playback`, `ingest/*`, `reading/*`), with storage/capabilities/settings and
`lifecycle.py` supplying conditional routers and async ingest/transcode loops.

`lifecycle.configured_routers()` mounts library routers when
`POTAETO_LIBRARY_ENABLED` (default on) and reading when
`POTAETO_READING_ENABLED` (default on). `startup()` launches ingest/transcode
workers only when library is enabled, `POTAETO_LIBRARY_WORKER` is on, and
`settings.scheduler_enabled` is on; `shutdown()` cancels and awaits them. Tools
follow the same gates.

## Data model

All existing tables are in frozen baseline migrations (the module currently
has no `migrations/` directory; new changes belong in
`apps/orchestrator/app/modules/library/migrations/NNNN_*.sql`):

- `0013_library.sql`: `works`, `recordings`, `chapters`, `assets`,
  `book_sources`, `imports`, `import_events`, `listening_progress`, `bookmarks`,
  `playback_state`, `playback_commands`, and FTS5 `works_fts` (indexed from
  title/author/narrator/description via triggers).
- `0014_media_variants.sql`: `media_variants` (kind `hls|m4b`, status
  `pending|ready|failed|stale|blocked`, unique on asset+kind+params_hash) and
  `transcode_jobs` (lease-based queue).
- `0017_reading.sql`: `reading_text_sources` (one per user/work/format
  `epub|azw3|mobi`, cached map path) and `reading_progress` (one per
  user/work/source `kindle|koreader|audio|manual`, position kinds `lpr|percent|
  char_offset|audio_seconds`).
- `0020_progress_trace.sql`: append-only `listening_progress_events` audit
  (user, asset, work, chapter, source, device, old/new positions/status/time,
  `applied`, `reason`, `raw_json`); intentionally has no FK so history survives
  work/asset deletion.

Core hierarchy: work → recording(s) → chapter(s) → asset(s). LibriVox books are
metadata-only imports whose remote assets point at Internet Archive URLs;
personal recordings are local assets in scan roots or uploaded files published
under the library root. Chapter-per-file books have one asset per chapter;
single-file books keep chapter times inside one asset.

## Flows and invariants

### Ingestion

- **Imports** are durable rows (`queued → running → succeeded|failed|cancelled`)
  with lease ownership, attempt counts, and `import_events`. LibriVox imports
  are unique while active on `(kind, remote_id)` (409 `import_in_progress`).
  Metadata comes from `LIBRIVOX_API_BASE` (default `https://librivox.org`);
  search failures map to 502 `librivox_unavailable`.
- **Scan** roots come from `POTAETO_LIBRARY_SCAN_ROOTS`. The scanner groups one
  folder per work, ignores hidden/skip directories and symlink escapes, and
  never moves, renames, or deletes owner files.
- **Upload** streams to `incoming/`, enforcing `max_upload_bytes` (default
  2 GiB) and hashing with SHA-256 while writing; filenames are sanitized before
  publishing under `works/<work_id>/`. `LibraryPaths` resolves every path
  inside the single writable library root and rejects absolute paths,
  traversal, and symlink escapes.
- **Workers** (`runtime.py`) run synchronous `run_once()` calls in a thread and
  poll every 2 s when idle. The ingest worker claims one import at a time,
  probes files (`ffprobe` → mutagen → extension fallback), writes
  work/recording/chapter/asset rows, and enqueues transcode jobs.
- **Transcode** (`TranscodeService`/`TranscodeWorker`) produces AAC-LC 64 kbps
  mono 44.1 kHz loudness-normalized (`-18 LUFS`, `LRA 11`, `-3 dBTP`) faststart
  M4B plus 10 s fMP4 HLS, verifies outputs, and records variants. Missing
  `ffmpeg`/`ffprobe` marks jobs/variants `blocked` rather than crashing; source
  assets remain playable.

### Playback and progress

- **Tickets** (`media_token.py`) are HMAC-SHA256 `v1.<payload>.<sig>` tokens
  with `{a: asset, k: kind, u: user, d: device, e: expiry}` and optional `v`
  variant; kinds are `m4b`, `hls`, `journal`. Verification is constant-time and
  checks expiry/kind. Default TTL is 24 h (`POTAETO_MEDIA_TICKET_TTL_SEC`);
  no secret disables tickets (`503 media_ticket_disabled`).
- **Media** routes serve a ready M4B variant if present, else the local original
  (`FileResponse`, private cache, strong ETag) or a proxied remote URL after
  SSRF validation, with Range passthrough. HLS playlists are `no-cache`; only
  `index.m3u8`, `init.mp4`, and `seg_*.m4s|mp4` may be served, and variant
  paths must stay under the library root.
- **Listening progress** is unique per `(user_id, asset_id)`. Writes append an
  audit row in `listening_progress_events` (best-effort; audit failure never
  fails the write). Older `client_updated_at` writes are ignored
  (`reason=stale_client_time`), omitted `chapter_id` preserves the stored value,
  and completion defaults to true within 15 s of duration unless explicit.
- **Playback state/commands**: `playback_state` holds one heartbeat row per
  user; older than 90 s means no active player. Commands (`play`, `pause`,
  `resume`, `seek`, `next_chapter`, `prev_chapter`, `set_speed`) resolve
  work/chapter/asset targets, expire after 60 s, are polled by
  `PlaybackCommandBridge`, and acked idempotently (`applied|failed`). Agent
  tools fail with `no_active_player` instead of claiming success. Bookmarks are
  user/work scoped and soft-deleted.

### Reading sync

- **Text import** resolves an EPUB/AZW3/MOBI path inside configured reading
  roots (`POTAETO_READING_SCAN_ROOTS`, defaulting to library roots/root),
  extracts a chapter/paragraph map (EPUB char offsets; AZW3/MOBI byte offsets
  need KindleUnpack via `POTAETO_KINDLEUNPACK`), and caches it as `map.json`
  under the reading root. Extraction is defensive: corrupt entries produce
  warnings, never silent truncation.
- **Mapping** (`reading/mapping.py`) converts Kindle `lpr`/percent/char offsets
  to audio time and back. Priority: title-matched audio chapters
  (`audio_chapters_1to1`, confidence 1.0), manual anchors (1.0), proportional
  across narrated chapters (0.6 with byte space, 0.3 percent-only). Front/back
  matter and non-narrated chapters are skipped; non-narrated targets return
  `not_narrated` rather than guessing. "Play from Kindle" subtracts a recall
  window (default 45 s, max 120 s, never below zero).
- **Positions** are per user/work/source; `effective_audio` trusts an explicit
  `reading_progress` audio row first, else converts library
  `listening_progress` (adding preceding chapter offsets for chapter-per-file
  books). Kindle positions older than `POTAETO_READING_STALE_SECONDS` (24 h
  default) are marked stale. `reading_play` builds a to-audio plan, requires an
  active player, and enqueues a `play` command at the mapped audio position.
- **Return trip never writes a Kindle.** `to_kindle` builds base64 sidecar +
  annotation from configured templates; `POST /kindle/sync` validates
  annotation/sidecar position match, matches the work by explicit id, ASIN, or
  normalized title, stores the Kindle position, patches KRDS value frames and
  annotation JSON for the target `lpr`, and returns one-time download URLs with
  short-lived HMAC tokens (`POTAETO_READING_SYNC_SECRET` or media-ticket secret
  fallback). Sync files live under `<reading root>/<work_id>/sync/`, old files
  are pruned after 1 h, and `GET /kindle/files/{token}` requires device auth,
  verifies user/expiry, consumes once, and deletes the file after download.

## API contract summary

- All `/v1/library` and `/v1/reading` JSON routes use device auth
  (`require_device`, `ctx.user_id`) and scope rows to that user; missing foreign
  works/bookmarks return 404. Media/HLS file routes authenticate with signed
  tickets (or device auth for non-ticketed `/media`).
- Pydantic validation errors return 422; service `ValueError` maps to 400
  (or 409 in reading conflicts/playback state); missing rows return 404.
- Library responses use snake_case dicts built from SQLite rows; frontend
  normalizers convert to camelCase. Reading responses include `{ok: true, ...}`
  status/capability payloads.

## Feature flags and settings

- Library (`POTAETO_LIBRARY_ENABLED` default true): `POTAETO_LIBRARY_DIR`
  (`<db dir>/library`), `POTAETO_LIBRARY_SCAN_ROOTS`,
  `POTAETO_LIBRARY_MAX_UPLOAD_BYTES` (2 GiB), `POTAETO_LIBRARY_MIN_FREE_BYTES`
  (512 MiB), `POTAETO_PROBE_TIMEOUT_SEC` (20), `POTAETO_MEDIA_TICKET_SECRET`,
  `POTAETO_MEDIA_TICKET_TTL_SEC` (86400), `LIBRIVOX_API_BASE`,
  `POTAETO_LIBRIVOX_TIMEOUT_SEC` (15), `POTAETO_LIBRARY_WORKER` (true),
  `POTAETO_FFPROBE_PATH`, `POTAETO_FFMPEG_PATH`.
- Reading (`POTAETO_READING_ENABLED` default true): `POTAETO_READING_ROOT`
  (`<db dir>/reading`), `POTAETO_READING_SCAN_ROOTS`, `POTAETO_KINDLEUNPACK`,
  `POTAETO_KINDLE_TEMPLATE`, `POTAETO_KINDLE_ANNOTATION_TEMPLATE`,
  `POTAETO_RECALL_MAX_SECONDS` (120), `POTAETO_RECALL_DEFAULT_SECONDS` (45),
  `POTAETO_READING_STALE_SECONDS` (86400), `POTAETO_READING_SYNC_SECRET`,
  `POTAETO_READING_SYNC_TOKEN_TTL` (300 s). Workers also require
  `POTAETO_SCHEDULER_ENABLED`.

## Dependencies and external sidecars

- Backend `depends_on = []`; frontend `frontend_depends_on = []`. Kernel
  services: auth/device, DB/migrations, SSRF validation, module system,
  scheduler flag. Consumed by `journal` (public ticket/local-media helpers).
- External optional binaries: `ffprobe`, `ffmpeg`, `mutagen` (Python),
  KindleUnpack. Network: LibriVox API and remote media hosts (SSRF-checked).
  Device: Android Tauri plugin `tauri-plugin-audiobook` (Rust + Kotlin Media3
  1.11.1 foreground service); web/desktop use the HTML audio engine.

## Historical docs caveat

The dated specs in `docs/` describe design intent and the pre-module layout
(`app/library/`, `app/api/library.py`, `src/lib/audio/`); current code lives
under `apps/orchestrator/app/modules/library/` and `src/modules/library/`.
Their tickets, queue, transcode, and plugin invariants still apply; the
original 15-minute ticket TTL is now 24 h.

## Known limitations

- **Remote-source media proxy:** `api.py` calls `remote_media_response(source_ref, request)` while `streaming.remote_media_response` currently requires an explicit `httpx.AsyncClient` argument, so streaming an upstream/remote-source asset raises before proxying. Local assets, HLS variants, and the unit-tested helper path are unaffected. Wire a lifespan-managed `httpx.AsyncClient` (redirects disabled) and add an endpoint test before relying on remote-source playback.
