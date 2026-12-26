# Library & Reading

Audiobook library for Potaeto: imports (LibriVox, folder scans, uploads),
probing, optional ffmpeg transcoding to faststart M4B and fMP4 HLS, ticketed
range/HLS playback, listening progress, bookmarks, a queued remote-control
contract for the player, and Kindle ↔ audiobook reading sync. Includes the
Android `tauri-plugin-audiobook` native player plugin.

## Owned surfaces

| Surface | Paths |
|---|---|
| Backend | `apps/orchestrator/app/modules/library/` (including `reading/` and `ingest/`) |
| Backend tests | `apps/orchestrator/tests/test_library_*.py`, `test_reading_*.py` |
| Frontend | `src/modules/library/` (`lib/`, `components/`, `audio/`, `native/`), `src/app/library/` |
| Native | `src-tauri/plugins/tauri-plugin-audiobook/` |
| Docs | `modules/library/` |

The manifest registers the global overlay `OpenPlayerNav`
(`library-open-player`). There is no `paths.frontend_public` entry; shell pages
compose the library components directly.

## Backend public API

`app/modules/library/__init__.py` exports `LibraryTools`, `ReadingTools`,
`MediaTicketError`, `MediaTicketSigner`, `ticket_signer`,
`library_settings`, `reading_settings`, `local_media_response`. Kernel
`agent/prompts.py` defines `LIBRARY_INSTRUCTION` and `READING_INSTRUCTION`,
appended when `library_play`/`reading_play` are registered.

### Library endpoints (`/v1/library`)

Routers mount only when `library_settings().enabled`; all routes except
ticketed media/HLS require `require_device`.

- Works: `GET /works`, `GET /works/{id}`, `PATCH /works/{id}` (title, author,
  narrator, description), `DELETE /works/{id}` (soft), `GET /works/{id}/chapters`.
- Progress/bookmarks: `GET /works/{id}/progress`, `GET /progress`,
  `PUT /progress/{asset_id}`, `GET /progress/{asset_id}/trace`,
  `DELETE /progress/{asset_id}`, `GET/POST /works/{id}/bookmarks`,
  `DELETE /bookmarks/{id}`.
- Status: `GET /status` (capabilities, free bytes, counts, no absolute paths).
- Media: `POST /assets/{asset_id}/ticket` (`variant: m4b|hls`) returns
  `{token, url, expires_at, mime_type, bytes, duration_seconds}`;
  `GET|HEAD /media/{asset_id}` accepts `?t=` ticket or device auth;
  `GET|HEAD /hls/{token}/index.m3u8` and `/hls/{token}/{file:path}` use path
  tickets.
- Imports: `POST /imports` (LibriVox), `POST /imports/scan`,
  `POST /imports/upload` (all 202), `GET /imports`, `GET /imports/{id}`,
  `GET /imports/{id}/events`, `POST /imports/{id}/cancel`,
  `POST /imports/{id}/retry`, `GET /sources/librivox/search`.
- Player bridge: `GET|PUT /player`, `POST /player/commands`,
  `GET /player/commands`, `POST /player/commands/{id}/ack`.

### Reading endpoints (`/v1/reading`)

Mounted when `reading_settings().enabled`; every route requires a paired
device:

- `GET /status`, `GET /works`, `POST|GET /works/{work_id}/text`,
  `GET /works/{work_id}/status`
- `POST /works/{work_id}/kindle`, `/audio`, `/plan`, `/play`, `/to-kindle`
- `PUT /works/{work_id}/anchors`
- `POST /kindle/sync` (multipart annotation + `.azw3f`, optional `work_id`)
  returning sidecar/annotation download URLs
- `GET /kindle/files/{token}` (short-lived, user-scoped, one-time download)

## Agent tools

- `LibraryTools` (`library_search`, `library_play`, `library_pause`,
  `library_resume`, `library_progress`, `library_next_chapter`,
  `library_previous_chapter`, `library_seek`, `library_set_speed`) when
  library is enabled. Playback tools resolve a target and enqueue exactly one
  expiring command; no player heartbeat within 90 s yields `no_active_player`.
  Imports/scans/deletes are not exposed as tools.
- `ReadingTools` (`reading_status`, `reading_play`, `reading_sync`) when
  reading is enabled. `reading_sync` returns a sidecar payload for manual
  application and never writes to a Kindle.

## Frontend and native

- `lib/` — `LibraryApi` (works, detail, chapters, progress, tickets, LibriVox
  search/import, scan, upload, imports, status, bookmarks), wire types and
  normalizers, formatting, play-request mapping, and `LibraryPlayerApi` /
  `createPlaybackBridgeApi` for heartbeat + command ack.
- `audio/` — one shared `AudioEngine` per client: `HtmlAudioEngine` (`<audio>`
  element, Media Session) on web/desktop and `NativeAudioEngine` (Android Tauri
  Media3 plugin) on Android. `PlayerStore` owns playback state, resume,
  chapter-per-file URLs, sleep timer, bookmarks, and progress persistence
  (local every 10 s, server every 30 s); `progress.ts` posts best-effort
  updates.
- `native/audiobook.ts` — the only place that knows `plugin:audiobook|*`
  command names and payloads; degrades cleanly outside Tauri/Android.
- `components/` — `LibraryShell`/`PlayerProvider` (mounted by
  `src/app/library/layout.tsx`; chat also mounts `PlayerProvider`),
  `MiniPlayer`, `PlayerSheet`, `ChapterList`, `Timeline`, `SpeedSheet`,
  `SleepTimerSheet`, `PlaybackCommandBridge`, `OpenPlayerNav`, `LibraryGrid`,
  `WorkCard`, `WorkDetail`, `useLibraryPlayback`, `ImportPanel`,
  `LibriVoxSearch`, `ScanPanel`, `UploadForm`, `SheetShell`.
- Routes: `src/app/library/page.tsx`, `/library/work?id=`, `/library/add`.
- Native plugin: Rust crate + Kotlin Media3 foreground service
  (`tauri-plugin-audiobook`) exposing initialize/configure/play/pause/resume/
  stop/seek_to/set_rate/set_sleep_timer/get_state/consume_open_player/dispose
  and `state`/`open_player` events. Android-only; desktop uses the HTML engine.

## Tests and commands

```bash
python3 scripts/modules.py test library      # add --backend or --frontend
(cd apps/orchestrator && uv run --extra dev pytest -q tests/test_library_*.py tests/test_reading_*.py)
npx vitest run src/modules/library
python3 scripts/modules.py check && python3 scripts/check_boundaries.py
bash scripts/check-pii.sh
(cd src-tauri && cargo check)   # when touching the native plugin
```

## Docs index

- [DESIGN.md](DESIGN.md) — architecture, data model, flows, invariants, API.
- [PATTERNS.md](PATTERNS.md) — tickets, storage safety, ingest/transcode,
  reading mapping, frontend patterns, pitfalls.
- [AGENTS.md](AGENTS.md) — working rules and recipes for agents.
- [docs/audiobooks-phase-1-design.md](docs/audiobooks-phase-1-design.md) —
  library, imports, playback, and tickets design; [phase 1 plan](docs/audiobooks-phase-1-plan.md).
- [docs/audiobooks-12h-tauri-plan.md](docs/audiobooks-12h-tauri-plan.md) —
  long-audiobook transcode/HLS and native Tauri player plan.
- [Repository architecture](../../docs/ARCHITECTURE.md) and
  [shared patterns](../../docs/PATTERNS.md).

> Files under `docs/` are dated historical designs/specs/plans for this module; many retain pre-module paths (for example `app/...` or `src/lib/...`). Treat the current code, this README, and `DESIGN.md` as authoritative; use dated files for rationale, invariants, and rollout history.
