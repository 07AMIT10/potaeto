# Audiobooks 12h + Native Tauri Player — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Make a 12-hour single-file recording a first-class experience: transcode to AAC 64k mono, dual delivery (HLS fMP4 + faststart M4B), path-ticket HLS auth, long-lived media tickets, and a native Android Media3 player exposed through a Tauri 2 plugin.

**Architecture:** Backend adds a `media_variants` + `transcode_jobs` queue, an ffmpeg pipeline (`probe → loudnorm → M4B → HLS`), and HLS serving. Tauri adds a local plugin crate `tauri-plugin-audiobook` with a Rust JNI bridge and a Kotlin `MediaSessionService` (ExoPlayer + Media3 1.11.1). Frontend uses `NativeAudioEngine` on Android Tauri and `HtmlAudioEngine` elsewhere.

**Tech Stack:** Python 3.13/FastAPI/SQLite/ffmpeg 9.x; Tauri 2.12, Rust 2021, Kotlin 2.2, Media3 1.11.1; Next.js 16/React 19/Vitest.

**Spec:** `docs/superpowers/specs/2026-11-20-audiobooks-phase-1-design.md`

## Global Constraints

- Additive on `feat/audiobooks`; do not modify release-5 feature code.
- No repo docs for research; research lives in agent-memory.
- HLS auth uses a **path token**; query tickets do not propagate to segments.
- Never `-copyts`; always `-avoid_negative_ts make_zero`; assert first segment `dts_time == 0`.
- `-map 0:a:0` is mandatory when remuxing an M4B (it carries a chapter text track).
- Media ticket TTL for books is 24 h; refresh on 403 is a client fallback.
- One global audio engine per client; native on Android Tauri, `<audio>` elsewhere.
- Every new backend behavior gets a pytest; every new frontend logic gets a Vitest; Rust gets `cargo check` where the toolchain allows.

## Interfaces

### Media variants (Agent A → Agent B)
```
media_variants(id, asset_id, kind, path, status, bytes, duration_ms, params_hash, created_at, updated_at)
  kind in ('hls','m4b')
transcode_jobs(id, asset_id, status, stage, progress, params_json, error, lease_owner, lease_until, created_at, updated_at)
```
`MediaVariantRepo.get_for_asset(asset_id) -> dict[kind, row]`; `upsert(...)`.

### Ticket API (Agent B)
```
POST /v1/library/assets/{asset_id}/ticket
  body {variant?: "m4b"|"hls"}  (default m4b)
  -> {token, url, expires_at, mime_type, bytes, duration_seconds}
     m4b: /v1/library/media/{asset_id}?t=...
     hls: /v1/library/hls/{token}/index.m3u8
GET|HEAD /v1/library/hls/{token}/index.m3u8
GET|HEAD /v1/library/hls/{token}/{init.mp4|seg_*.m4s}
```
Path token payload includes `a` (asset), `k` (kind), `u`, `d`, `e`.

### Work detail (Agent B)
`GET /v1/library/works/{id}` adds:
```
"asset_id": "...", "variants": {"m4b": true, "hls": true}
```
Recording-level asset = the asset with `chapter_id IS NULL`, else the first asset.

### Tauri plugin (Agent C)
```
plugin:audiobook|initialize            -> AudioState
plugin:audiobook|play {request:{url,mediaId,title,artist,artworkUrl,durationMs,startPositionMs,rate,isHls,chapters}}
plugin:audiobook|pause|resume|stop
plugin:audiobook|seek_to {positionMs}
plugin:audiobook|set_rate {rate}
plugin:audiobook|set_sleep_timer {durationMs}
plugin:audiobook|get_state -> AudioState
plugin:audiobook|dispose
listener: audiobook / "state" -> AudioState
```

### AudioEngine (Agent D)
```ts
interface AudioEngine {
  load(req: PlayRequest): Promise<PlayerState>;
  play(): Promise<PlayerState>;
  pause(): Promise<PlayerState>;
  seek(positionMs: number): Promise<PlayerState>;
  setRate(rate: number): Promise<PlayerState>;
  setSleepTimer(durationMs: number | null): Promise<void>;
  getState(): Promise<PlayerState>;
  onState(cb: (s: PlayerState) => void): () => void;
  dispose(): Promise<void>;
}
```

---

### Task 1: Backend media pipeline (Agent A)

**Files:** `app/db/migrations/0014_media_variants.sql`, `app/db/repositories/media_variants.py`, `app/library/transcode.py`, `app/library/ingest/worker.py`, `tests/test_library_transcode.py`, `tests/test_library_media_variants.py`.

- [ ] Migration 0014 with `media_variants` and `transcode_jobs`; idempotent.
- [ ] `MediaVariantRepo`: `upsert`, `get_for_asset`, `set_status`, `claim_next` (rowid FIFO, lease), `finish`, `fail`.
- [ ] `TranscodeService`:
  - `plan(asset, source_path, chapters, settings, caps) -> TranscodePlan`
  - `render_m4b(plan, runner)`: two-pass loudnorm `-18 LUFS/-3 dBTP`, `-ac 1 -ar 44100 -c:a aac -b:a 64k`, `-f ipod -brand M4B -movflags +faststart`, chapters ffmetadata.
  - `build_hls(m4b, outdir, runner)`: `-map 0:a:0 -c:a copy -f hls -hls_time 10 -hls_playlist_type vod -hls_segment_type fmp4 -hls_fmp4_init_filename init.mp4 -hls_segment_filename seg_%04d.m4s -hls_flags independent_segments+temp_file -avoid_negative_ts make_zero`.
  - `verify`: playlist exists, `EXT-X-MAP`, `EXT-X-ENDLIST`, segment count > 0, first `dts_time == 0` (ffprobe), M4B `moov` before `mdat`.
  - Inject a `runner` callable so tests never invoke ffmpeg; skip real ffmpeg when absent.
- [ ] `LibraryIngestWorker` enqueues a transcode job for personal local single-file assets; does not block publish. Add `TranscodeWorker.run_once()` processing one job with lease.
- [ ] Tests: command construction, plan idempotency, enqueue on upload/scan, claim FIFO, verification failure surfaces `failed`, no ffmpeg -> job `blocked` not crash.

### Task 2: HLS API + tickets + asset exposure (Agent B)

**Files:** `app/library/media_token.py`, `app/library/settings.py`, `app/api/library.py`, `app/api/library_hls.py`, `tests/test_library_hls.py`, `tests/test_library_api.py`.

- [ ] Ticket payload adds `k` (kind) and optional `v` (variant); `issue(..., kind="m4b")`. Default TTL 86400 (24h). Keep verify backward-compatible.
- [ ] `POST /assets/{id}/ticket` accepts `{variant}`; m4b returns media URL; hls returns path-ticket playlist URL.
- [ ] `GET|HEAD /v1/library/hls/{token}/index.m3u8` and `/hls/{token}/{file}`: validate path token, check `k == "hls"`, asset matches, file exists, no traversal; serve playlist `application/vnd.apple.mpegurl` with `no-cache`; init/segments `audio/mp4`/`video/iso.segment` with immutable caching; `404` (not HTML) for missing segments.
- [ ] Work detail adds `asset_id` and `variants` availability; chapters include `start_seconds`/`end_seconds`.
- [ ] Tests: path ticket roundtrip, wrong asset 403, expired 403, playlist relative URIs, segment 404 JSON, Range on M4B still works, TTL 24h, detail asset exposure.

### Task 3: Tauri native audiobook plugin (Agent C)

**Files:** `src-tauri/Cargo.toml`, `src-tauri/src/lib.rs`, `src-tauri/capabilities/mobile.json`, `src-tauri/plugins/tauri-plugin-audiobook/**`.

- [ ] Bump `tauri`/`tauri-build` floors to `2.12`; keep lock. Add path dependency.
- [ ] Plugin crate: `Cargo.toml` with `links = "tauri-plugin-audiobook"`, `build.rs` with `android_path("android")` and commands including `register_listener`/`remove_listener`, Rust bridge (`PluginHandle::run_mobile_plugin`), desktop stub.
- [ ] Android module: `build.gradle.kts` with Media3 1.11.1 (`exoplayer`, `exoplayer-hls`, `session`), manifest service `mediaPlayback`, strings/drawable.
- [ ] Kotlin: `AudiobookPlugin` (`@TauriPlugin`, commands initialize/play/pause/resume/stop/seekTo/setRate/setSleepTimer/getState/dispose), `AudiobookPlayer` (ExoPlayer, audio focus speech, noisy, wake mode, cache, HLS, metadata/chapters extras), `AudiobookService` (`MediaSessionService`, notification, media buttons ±30s).
- [ ] Register plugin in `lib.rs`; add `audiobook:default` capability.
- [ ] `cargo check` (host) must pass for the plugin crate; Android Gradle build if JDK/SDK available; otherwise document the exact command and leave code compile-ready.

### Task 4: Frontend audio engine + native bridge (Agent D)

**Files:** `src/lib/native/audiobook.ts`, `src/lib/audio/{types,engine,native-engine,html-engine,store,media-session,progress}.ts`, `src/components/library/{PlayerProvider,MiniPlayer,PlayerSheet,Timeline,ChapterList,SleepTimerSheet,SpeedSheet}.tsx`, tests.

- [ ] `isNativeAudioAvailable()`: Tauri + Android. Dynamic import `@tauri-apps/api/core`; no hard failure in web/Vitest.
- [ ] `NativeAudioEngine`: invoke commands, `addPluginListener('audiobook','state')`, map state to `PlayerState`.
- [ ] `HtmlAudioEngine`: one `<audio>`, `preload="metadata"`, Range, Media Session, 10s progress / 30s server.
- [ ] `PlayerStore` with coarse + position channels; progress persistence; resume.
- [ ] UI: mini-player, sheet, timeline with chapter ticks, chapter list, ±30s, speed, sleep timer (end-of-chapter), bookmarks.
- [ ] Tests: engine selection, state mapping, no two engines, position throttle, chapter seek math.

### Task 5: Library UI (Agent E)

**Files:** `src/lib/library/{types,api,format}.ts`, `src/app/library/page.tsx`, `src/app/library/work/page.tsx`, `src/app/library/add/page.tsx`, `src/components/library/{LibraryGrid,WorkCard,WorkDetail,ImportPanel,LibriVoxSearch,ScanPanel,UploadForm}.tsx`, tests.

- [ ] API client over `CoreClient` (reuse auth/credentials).
- [ ] `/library`: grid, search, continue listening, source badges.
- [ ] `/library/work?id=`: detail, chapters, resume, import variants, play button using `PlayerProvider`.
- [ ] `/library/add`: LibriVox search/import, scan roots, upload.
- [ ] Static export constraints: query params, `<Suspense>`, client components.
- [ ] Tests: API normalization, empty/error states, resume label.

### Task 6: Integration + verification (controller)

- [ ] Wire routers/worker in `app/main.py` with guarded hooks (approved).
- [ ] Add `/library` nav entry.
- [ ] Run backend pytest, frontend Vitest/build if `node_modules` available, `cargo check`, PII scan.
- [ ] Update memory with the final state and any deviations.

## Acceptance

1. A 12h personal upload creates a transcode job; when ffmpeg is available it produces `book.m4b` + `hls/index.m3u8` with ≥ 4,000 segments and first `dts_time == 0`.
2. `POST /ticket {variant:"hls"}` returns a path-ticket playlist URL; relative segment URIs load without a query token.
3. A 24h ticket survives a long listen; expired/wrong-asset tickets 403.
4. Work detail exposes `asset_id` + variant availability.
5. Tauri Android plays HLS in a foreground `MediaSessionService`, shows lock-screen controls, survives the WebView backgrounding, and reports position.
6. Web/PWA still plays the M4B with `<audio>` and Range.
7. `pytest`, `vitest`, `cargo check`, `check-pii.sh` pass where the environment supports them.
