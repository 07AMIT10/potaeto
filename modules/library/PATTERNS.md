# Library & Reading — Patterns

## Media tickets and file safety

- Media elements cannot send an Authorization header, so browser playback uses
  HMAC tickets (`MediaTicketSigner`): `v1.<base64url-json>.<hmac-sha256>`,
  payload `{a asset, k kind, u user, d device, e expiry}` (plus optional `v`).
  Verify signature with `hmac.compare_digest`, check expiry and kind, and bind
  asset/kind at the route. Never log tokens or put long-lived secrets in URLs;
  tickets are disabled when no secret is configured.
- HLS tokens travel in the URL path; playlists must be `no-cache` and segments
  immutable (`private, max-age=31536000, immutable`). Only
  `index.m3u8`, `init.mp4`, and `seg_*.m4s|mp4` may be served, and the resolved
  directory must stay inside the library root. Reject symlinks and `..`.
- `LibraryPaths` is the only writable tree: resolve every managed path and
  verify `relative_to(root)`; scan roots are read-only and files are never
  moved/renamed/deleted. Local media responses set
  `X-Content-Type-Options: nosniff` and private caching. Remote media URLs pass
  SSRF validation before proxying with Range passthrough; personal uploads are
  private and never redistributable by default.
- Reading sync files live under `<reading root>/<work_id>/sync/`; download
  tokens are user/work/kind/filename scoped, short-lived, consumed once in
  memory, and files are deleted after download. Keep the token route behind
  device auth and 404 on user mismatch.

## Persistence and concurrency

- Web and reading code own SQLite via `BaseRepo.write_transaction()` (shared
  locked connection). `listening_progress` writes must append to
  `listening_progress_events` inside the same transaction but tolerate trace
  failures (best effort). Ignore out-of-order writes with older
  `client_updated_at`; keep `chapter_id` when omitted.
- Imports and transcode jobs use conditional lease claims (`claim_next`,
  `lease_owner`, `lease_until`). Re-running an import/transcode is safe; never
  duplicate active LibriVox imports (unique partial index → 409).
- Transcode workers run in `asyncio.to_thread`; keep blocking ffmpeg/SQLite
  work out of the event loop. Missing binaries are `blocked`, not crashes.
- `library_settings()`/`reading_settings()` are `lru_cache`d. Tests that change
  env vars must call `.cache_clear()`; routers/tools are gated at app creation.

## Reading sync invariants

- Never write to a Kindle from the core: `to_kindle` and `reading_sync` return
  sidecar/annotation payloads or URLs for the device-side script to apply.
- Mapping must not invent audio times for non-narrated chapters
  (`not_narrated`). Confidence: 1.0 for chapter/audio match or manual anchors,
  0.6 proportional with byte space, 0.3 percent-only. Skip front/back matter;
  honor the recall window (default 45 s, max 120 s) and never go below 0.
- Kindle `lpr` is a byte offset into KF8 rawml; EPUB has char offsets only and
  cannot write a sidecar (`no_byte_space`). AZW3/MOBI extraction requires
  KindleUnpack; surface that as an explicit error, not a silent fallback.
- Text imports must resolve inside configured reading roots; reject paths
  outside them. Report extraction warnings rather than dropping data silently.
- `effective_audio` trusts explicit `reading_progress` audio rows first, then
  library `listening_progress` (with chapter offsets for chapter-per-file
  books). Kindle staleness is time-based (`stale_after_seconds`).

## Agent and player bridge patterns

- Playback tools enqueue exactly one command via `PlaybackService.enqueue`
  after resolving owned targets; without a recent heartbeat (<90 s) they return
  `no_active_player`. Commands expire after 60 s and are acked idempotently.
- Never expose destructive/import/scan tools to the agent. Tools return
  `{ok: false, error: ...}` envelopes on expected failures.
- `PlaybackCommandBridge` polls/acks/heartbeats best-effort; a network failure
  must never interrupt audio already playing. Progress reporting is
  best-effort (`ProgressSink`, keepalive on pagehide).

## Frontend and native patterns

- Exactly one `AudioEngine` per client (`createAudioEngine()` caches it):
  `NativeAudioEngine` only on Android Tauri, `HtmlAudioEngine` elsewhere. The
  native engine degrades to HTML if the bridge/plugin fails. Never create a
  second engine or register duplicate Media Session handlers.
- `PlayerStore` separates coarse snapshots from a 4 Hz position channel,
  persists a cross-route play request, and throttles progress (10 s local, 30 s
  server). Requests use ticket URLs verbatim; chapter-per-file books resolve
  the next chapter URL lazily via `resolveChapterUrl`.
- `native/audiobook.ts` is the only module touching `@tauri-apps/api/core`;
  dynamic import keeps web/Vitest bundles free of Tauri. All native calls are
  best-effort. The Android plugin owns playback in a Media3 foreground service
  (HLS selected explicitly by MIME type; sleep timer persisted).
- Routes use query parameters inside `Suspense` (static export); `/library`
  layout mounts `LibraryShell`; chat mounts `PlayerProvider` for agent commands.

## Testing patterns

- Backend tests inject fake probes, transcode runners, clocks, and temp dirs;
  they never require real ffmpeg/KindleUnpack/models. Cover tickets, path
  traversal, leases/idempotency, trace guards, mapping confidence/not-narrated,
  sync tokens, and two-user isolation.
- Frontend tests use a fake `AudioEngine`, mocked `fetch`, and injected clocks
  for the store/bridge; mock LibraryApi for panels; wait on UI/store state, not
  fixed delays. PATCH endpoints treat `None` as omitted; do not assume null
  clears fields without adding explicit semantics and tests.
