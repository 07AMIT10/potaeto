# Audiobooks Phase 1 — Design

**Status:** ready for implementation
**Branch:** `feat/audiobooks`, cut from `release-5-hardening`
**Date:** 2026-11-20

## Intent

Add a real audiobook library to Potaeto with two sources:

1. **LibriVox** — public-domain recordings, imported as metadata and streamed from the Internet Archive.
2. **Personal recordings** — audio the owner recorded themselves, stored on the `core-host` host and streamed locally.

The same library must serve both, with manual playback in the PWA/Tauri client and agent control through `/ask po`.

## Non-goals (Phase 1)

- Transcoding, loudness normalisation, derivative generation.
- HLS/DASH, offline downloads, background prefetch.
- Podcast/RSS, yt-dlp, or any source other than LibriVox + personal files.
- Multi-user sharing, public links, per-work ACLs.
- Embedded m4b chapter extraction, cover-art extraction, PDF/booklet assets.
- Resumable/chunked upload (single-request upload only in Phase 1).
- Sync/outbox integration; library rows never enter `/v1/sync`.

## Hard constraints

- **Additive on release 5.** No release-5 feature logic is modified. New code lives in new modules. Existing files receive only guarded registration hooks (router include, tool registration, nav entry), each isolated and documented.
- **SQLite**, same connection/pragma/repository conventions. New migration is `0013_library.sql`.
- **Device auth** via the existing `require_device` dependency. Media elements cannot send `Authorization`, so playback uses a short-lived HMAC ticket; same-origin cookies remain a fallback.
- **No secrets, personal paths, or hostnames in tracked files.** Use env settings and neutral placeholders.
- **Static Next.js export**: no dynamic route segments; detail pages use query parameters inside `<Suspense>`.

## Data model

Work → Recording → Chapter → Asset.

- **Work** — the abstract book (title, author, language).
- **Recording** — one performance/edition (`librivox` or `personal`).
- **Chapter** — ordered logical unit with `start_seconds`/`end_seconds`.
- **Asset** — a playable file (`local`) or URL (`remote`), with variant, MIME, bytes, duration, checksum, status.
- **book_sources** — provenance and remote identity (`librivox:{id}`, `archive:{identifier}`).
- **imports / import_events** — durable ingest queue and replayable progress.
- **listening_progress / bookmarks** — per-user resume and annotations.
- **playback_state / playback_commands** — one now-playing row per user plus the command queue the client applies.

Phase 1 cardinality is one chapter ↔ one asset. `start_seconds`/`end_seconds` are reserved for single-file multi-chapter books later.

## Sources

### LibriVox

- Metadata-only import: `GET /api/feed/audiobooks?id=…&extended=1&coverart=1`.
- Chapters from `sections[]`, ordered by `int(section_number)`; per-section readers preserved.
- Assets point at `archive.org/download/{identifier}/{file}`; playback is proxied by the core (hides the listener IP, keeps one ticket model, survives redirects).
- `length="0"` in RSS is ignored; IA `files[]` provides size/checksum.
- Import is idempotent on `(source, remote_id)`.

### Personal recordings

- Intake: configured read-only scan roots (`POTAETO_LIBRARY_SCAN_ROOTS`) and single-request uploads.
- One folder = one work; audio files = chapters; embedded tags override names where available.
- Owner files are never moved, renamed, or deleted in linked mode.
- Uploads land in `incoming/`, are hashed while streaming, then published to `works/<work_id>/`.
- Rights: `rights_basis=personal_recording`, `text_rights` recorded separately, `redistributable` computed server-side (false by default). A personal recording of an in-copyright text is private.

## API

All under `/v1/library`, device-authenticated unless marked ticket.

- `GET /works`, `GET /works/{id}`, `PATCH /works/{id}`, `DELETE /works/{id}`
- `GET /works/{id}/chapters`
- `GET /status` — capabilities, storage, counts (no absolute paths)
- `GET /works/{id}/progress`, `PUT /progress/{asset_id}`, `GET /progress`
- `GET/POST /works/{id}/bookmarks`, `DELETE /bookmarks/{id}`
- `POST /assets/{id}/ticket` → `{token, url, expires_at, mime_type, bytes}`
- `GET /media/{asset_id}?t=…` → 200/206/304/416, Range, strong ETag
- `GET /sources/librivox/search`
- `POST /imports` (LibriVox), `POST /imports/scan`, `POST /imports/upload`
- `GET /imports`, `GET /imports/{id}`, `GET /imports/{id}/events`, SSE stream, cancel/retry
- `GET/PUT /player`, `POST /player/commands`, `GET /player/commands`, `POST /commands/{id}/ack`, SSE command stream

## Player and agent

- One `<audio>` element per client; Media Session for lock screen.
- Manual controls apply locally first, then report progress.
- Agent tools (Phase 1): `library_search`, `library_play`, `library_pause`, `library_resume`, `library_progress`, `library_next_chapter`, `library_previous_chapter`.
- Playback tools are low-risk and auto-run; imports/scans/deletes are not exposed to the agent in Phase 1.
- Commands expire after 60 s; if no client heartbeat within 90 s the tool returns `no_active_player` rather than claiming success.

## Security

- Path resolution is ID-based; `Path.resolve()` must stay inside a configured root; symlink escapes rejected.
- Remote media proxy revalidates redirects with the existing SSRF policy; no arbitrary URL fetch from the agent.
- Media tickets are scoped to one asset, user, and device, TTL 15 min, HMAC-SHA256, constant-time compare.
- LibriVox licence is recorded as PD-US with a jurisdiction caveat; personal recordings carry an explicit attestation and are never redistributable unless text rights allow it.
- No audio bytes are cached in Phase 1; only metadata.

## Acceptance criteria

1. Fresh DB migrates to 0013; re-running is a no-op; 815 existing tests stay green.
2. Scan a folder of personal recordings → work/recording/chapters/assets created; unchanged files skipped on rescan; missing files marked, progress kept.
3. Import LibriVox id 253 → 37 chapters; re-import returns the same work with no duplicates.
4. Stream a 13-hour LibriVox chapter and a local file with `Range: bytes=0-1023` → 206 + correct `Content-Range`.
5. Resume position survives reload and a second device; bookmarks persist.
6. `PUT /player/state` + command queue → a connected client plays/pauses/seeks; stale commands never fire.
7. `library_play` via chat returns `queued` with an active client and `no_active_player` without one.
8. No absolute paths or tokens appear in API responses or logs.
9. `scripts/check-pii.sh` is clean.
