# Self Journal Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Daily front-camera video journal (Android app + laptop browser) that records device-first into a crash-safe local vault, syncs with hash-verified ACKs to Potaeto on the core host, transcribes + summarises into durable memory, backs up offsite for free, offloads video to a private YouTube channel, and can optionally surface non-interruptive live question bubbles while recording.

**Architecture:** One web capture path (segmented `MediaRecorder`, 30 s sealed segments) persists to a native Kotlin vault on Android (cloned from the Movement plugin's WAL store) or OPFS in the laptop browser; a per-segment idempotent upload protocol (`stage_upload` precedent) ACKs only after server-side SHA-256 verify + DB commit; server pipeline extracts audio, transcribes with word timestamps, summarises via the configured provider into `MemoryService` (kind `journal`), and indexes FTS5; nightly systemd user timers drain YouTube offload, offsite backup, and deletion tombstones. Phases from the spec are sequential tasks here because they share interfaces, but each task ends in independently testable software (tasks 1–3 alone = server + pipeline; +4–6 = usable journal in the browser).

**Tech Stack:** Python FastAPI + SQLite WAL (migrations, repositories mirroring movement), ffmpeg + whisper-cli, Next.js static PWA (Vitest), Tauri v2 Android WebView + Kotlin plugin, systemd user timers, YouTube Data API v3, S3-compatible free-tier object storage for backup (boto3), `cryptography` Fernet for bundle encryption.

**Spec:** `modules/journal/docs/self-journal-design.md`

## Global Constraints

- Zero out-of-pocket running cost; free tiers only (YouTube API quota 100 uploads/day default, offsite backup free quota). No paid storage/provider added.
- Retention always: local video deletion only under the §8.2 pressure trigger (journal video >180 GB or filesystem ≥70%), only YouTube-verified entries, newest 12 months always kept local.
- Recording is never gated on server health, network, Whisper, or provider availability.
- A segment is ACKed only after fsync + SHA-256 verify + DB commit; device copies are cleared only after backup-verified (§8.3), never on mere ACK and never to make vault room.
- Vault caps: phone 1 GB, laptop 15 GB. Server refuses ingest with `507` below 500 MB free.
- No video, frames, or face data to any LLM provider, ever. Journal text goes only to the already-configured Potaeto provider; live-helper OFF stops live listening only, nightly summary is a separate, visibly distinct consent.
- YouTube uploads set `privacyStatus=private` explicitly on every insert; date-only titles; no transcript text in titles/descriptions/captions.
- Delete propagates everywhere: local/device immediately, YouTube delete-and-verify promptly, offsite backup ≤7 days, with a visible "deletion pending backup purge" state meanwhile.
- Secrets (OAuth refresh token, backup key, ICS token) live in `0600` env/under existing secret patterns — never committed. Repo stays publishable: no real hosts/IPs/names/secrets in code, docs, tests, or commits (run `scripts/check-pii.sh` before every commit).
- Live helper: factory default OFF, remembered opt-in; bubbles ≤15 words, ≥60 s apart with backoff, max 5/session, never spoken, never focus-stealing.
- Crisis content: entry flagged, no crisis verbatim quote or crisis content in long-term memory, resources block on the entry detail view.
- Follow established repo patterns (movement plugin/repo/API shape, library staging, `LibraryPaths` escape protection, `BaseRepo`, `require_device` auth). Existing suites (Vitest, pytest, ruff, `tsc --noEmit`) stay green at every task boundary.

## Review Focus

- App killed or phone loses power between segment write and manifest append: user expects recovery to the last sealed segment with an honest "recovered" state and ≤30 s loss, never a phantom-synced segment. Pinned in Task 5 (web vault recovery) and Task 7 (native recovery scan).
- Core host unavailable for longer than the phone's 1 GB vault holds (~6 days): user expects seal-and-stop with a factual sync/export prompt, never silent overwrite of un-backed-up segments. Pinned in Task 5 (cap behaviour) and Task 7 (native cap).
- Upload ACK lost in transit and the client retries the same segment: user expects a duplicate ACK and exactly one stored copy/row. Pinned in Task 2 (`test_segment_reupload_is_duplicate_ack`).
- Whisper down, provider down, or garbled transcript: user expects visible `pending` states and queued retries, never a fabricated summary or a memory write built on errors. Pinned in Tasks 3–4 (pending states) and Task 8 (bubbles skip on incoherent input).
- Entry deleted on one device while its upload/offload is still pending on another: user expects the deletion to win everywhere within the stated bounds and never resurrect on the next sync. Pinned in Task 2 (tombstone fields), Task 5 (client must not re-upload a locally deleted entry), and Task 10 (tombstone drain).

---

### Task 1: Server foundation — migration 0031, settings, paths, repository

**Files:**
- Create: `apps/orchestrator/app/db/migrations/0031_journal.sql`
- Create: `apps/orchestrator/app/journal/__init__.py`, `apps/orchestrator/app/journal/settings.py`, `apps/orchestrator/app/journal/storage.py`
- Create: `apps/orchestrator/app/db/repositories/journal.py`
- Modify: `apps/orchestrator/app/config.py` (journal settings fields, following existing `_env_str` pattern)
- Test: `apps/orchestrator/tests/test_journal_repo.py`

**Interfaces:**
- Produces: `JournalSettings` constants — `SEGMENT_SECONDS=30`, `DISK_RESERVE_BYTES=500*1024*1024`, `OFFLOAD_TRIGGER_BYTES=180*1024**3`, `OFFLOAD_TRIGGER_FS_FRACTION=0.70`, `OFFLOAD_TARGET_FS_FRACTION=0.65`, `OFFLOAD_KEEP_MONTHS=12`, entry states (`receiving`, `server_verified`, `deleted`), transcript/summary statuses (`pending`, `done`, `failed`).
- Produces: `JournalPaths(root)` mirroring `LibraryPaths` (`managed_path` escape rejection, `free_bytes()`): `root` = `<db_dir>/journal`, `entry_video_dir(entry_id, captured_at) -> videos/YYYY/MM/<entry_id>/`, `segment_path(...)`, `part_path(...)`, `audio_path(entry_id)`, `thumb_path(entry_id)`.
- Produces: `JournalRepo(BaseRepo)` — `create_entry(user_id, data) -> dict` (idempotent on `(user_id, device_id, session_id)`), `get_entry`, `list_entries(user_id, before_id=None, limit=50)`, `record_segment(user_id, entry_id, seq, segment_id, sha256, nbytes, ext) -> {duplicate: bool, stored_bytes: int}`, `complete_entry(user_id, entry_id, duration_sec, segment_count) -> dict` (raises `ValueError` listing missing seqs), `mark_transcript` (also upserts the FTS row with transcript text, summary empty), `mark_summary(entry_id, summary_json, memory_ref, crisis_flag)` (upserts the same FTS row's summary column), `search(user_id, q, limit)`, `on_this_day(user_id, today_md)`, `get_settings/set_settings` (reminder time/tz, ICS token hash), `append_bubbles`, `enqueue_tombstone(user_id, entry_id, kind)`, `pending_tombstones`, `mark_tombstone_done`, `delete_entry(user_id, entry_id)`.
- Tables: `journal_entries` (spec §11 fields incl. `state`, `transcript_status`, `summary_status`, `crisis_flag`, `youtube_video_id`, `offloaded_at`, `backup_verified_at`, `deleted_at`), `journal_segments` (unique `(entry_id, seq)`, unique `(entry_id, sha256)`), `journal_fts` FTS5 (`entry_id, user_id, summary, transcript`), `journal_live_bubbles`, `journal_tombstones` (`kind in ('youtube','backup')`, `state`), `journal_settings` (key/value). Next migration number is 0031 (0030 is current head); plain `CREATE TABLE IF NOT EXISTS` is safe here (new tables only).

- [ ] Write failing repo tests: create is idempotent on `(user, device, session)`; `record_segment` duplicate sha returns `duplicate=True` without a second row; `complete_entry` with a missing seq raises and names it; rollback-reapply safety (run migrations twice on a scratch DB); FTS insert/search round-trip; `delete_entry` leaves a tombstone row per kind.
- [ ] Run: `cd apps/orchestrator && python -m pytest tests/test_journal_repo.py -q` — expected FAIL (module missing).
- [ ] Implement migration + settings + paths + repo. Config additions: `journal_dir_name="journal"` derived from db_path parent, `journal_public_url` (env `POTAETO_JOURNAL_PUBLIC_URL`, default `""`), `journal_yt_client_id/secret/refresh_token`, `journal_backup_bucket/endpoint_url/region/access_key_id/secret_access_key`, `journal_backup_key_file` (all env-backed, defaults empty).
- [ ] Run repo tests + `ruff check app/journal app/db/repositories/journal.py app/config.py`; commit.

### Task 2: Ingest/read API — sessions, segments, manifest, media, delete

**Files:**
- Create: `apps/orchestrator/app/api/journal.py`
- Modify: `apps/orchestrator/app/main.py` (import + `include_router(journal_router)` after `movement_router`, mirroring line 487 pattern)
- Test: `apps/orchestrator/tests/test_journal_api.py`

**Interfaces:**
- Consumes: Task 1 `JournalRepo`, `JournalPaths`; `require_device` auth and user scoping exactly as `app/api/movement.py`; `stage_upload` streaming pattern from `app/library/upload.py` (1 MiB chunks → `.part` → verify → `os.replace`); `local_media_response` Range serving from `app/library/streaming.py` (extend its MIME map with `.webm`/`.mov`/`.mp4` → `video/*` in this task if not already present).
- Produces (router prefix `/v1/journal`):
  - `POST /sessions` → 201 entry JSON (200 with `duplicate:true` on replay). Body: `{entry_id, device_id, session_id, captured_at, tz_offset_min, modality, prompt_text, energy_1_10, mood_1_5}`.
  - `HEAD /sessions/{entry_id}/segments/{seq}` → `{stored_bytes, sha256|null}`.
  - `PUT /sessions/{entry_id}/segments/{seq}` headers `X-Segment-Id`, `X-Sha256`, optional `Content-Range: bytes <start>-<end>/<total>` → `{segment_id, seq, sha256, stored_bytes, duplicate}`. Disk-reserve guard: `paths.free_bytes() < DISK_RESERVE_BYTES` → 507 before writing. Hash mismatch → 422, `.part` discarded, nothing ACKed.
  - `POST /sessions/{entry_id}/complete` body `{duration_sec, segment_count, manifest_sha256}` → `{state, missing_seqs}`; sets `server_verified` only when complete.
  - `GET /sessions` (list incl. `backup_verified_at`, `offloaded_at`, state fields — this is also the device-clear signal), `GET /sessions/{entry_id}`, `GET /sessions/{entry_id}/media/{seq}` (Range), `GET /search?q=&limit=`, `GET /on-this-day`.
  - `POST /sessions/{entry_id}/live-bubbles` body `{bubbles:[{category,text,engaged,pinned,shown_at}]}` (Task 8 populates; endpoint lands here).
  - `DELETE /sessions/{entry_id}` → purges files + rows + FTS in one tx, enqueues `youtube` and `backup` tombstones, repeats are no-op 200 (movement delete semantics).
  - `GET/PUT /settings` (`reminder_time`, `timezone`), `POST /settings/reminder-token/rotate` → `{token}` once (store only a hash).
  - `GET /reminder.ics?token=` — only the SHA-256 hash of the calendar token is stored (settings row); the incoming token is hashed and compared with `hmac.compare_digest`. The raw token exists only in the rotate response and the user's calendar subscription. `RRULE:FREQ=DAILY` + `VALARM`, `DTSTART` in the configured timezone. (Task 9 wires the user-facing flow; endpoint lands here so Task 2 is self-testable.)

- [ ] Write failing API tests: full lifecycle create→PUT 3 segments→complete→list shows `server_verified`; **`test_segment_reupload_is_duplicate_ack`** (same seq+sha twice → second `duplicate:true`, one row, one file); corrupt byte → 422 and entry still `receiving`; PUT beyond disk reserve → 507 (monkeypatch `free_bytes`); complete with missing seq → 400 naming it; foreign-user entry id → 404; delete → files gone, two tombstone rows, second delete 200; ICS token wrong → 401/403, right → 200 with `RRULE`.
- [ ] Run tests, confirm red.
- [ ] Implement router + register in `main.py`.
- [ ] Run `pytest tests/test_journal_api.py tests/test_movement*.py -q` (movement regression) + ruff; commit.

### Task 3: Media pipeline — audio/thumbnail extraction, word-timestamp STT, pipeline step

**Files:**
- Create: `apps/orchestrator/app/journal/media.py`, `apps/orchestrator/app/journal/pipeline.py`
- Modify: `apps/orchestrator/app/voice/stt.py` (add `transcribe_with_timestamps`)
- Modify: `apps/orchestrator/app/workflows/steps.py` (register `JournalPipelineStep`, type `"journal_pipeline"`, following `MemoryAddStep` at line ~633)
- Test: `apps/orchestrator/tests/test_journal_pipeline.py`, `apps/orchestrator/tests/test_journal_stt.py`

**Interfaces:**
- Produces: `WhisperStt.transcribe_with_timestamps(audio_path: str) -> list[dict]` returning `[{start: float, end: float, text: str}]` (word-level when the host whisper-cli JSON output provides it). Existing `transcribe() -> str` signature/behaviour unchanged. First sub-step is a host probe: run the deployed `whisper-cli --help`/a 5 s fixture and record which flag emits timestamps (e.g. `-oj`), in a comment on the method — do not guess the flag.
- Produces: `media.ffmpeg_path() -> str` (mirror the custom-binary discovery in `stt.py`: `shutil.which` then `~/potaeto/bin/ffmpeg`); `media.extract_audio(entry_dir, out_path) -> Path` (16 kHz mono Opus, ~64 kbps); `media.make_thumbnail(video_path, out_path) -> Path` (first clear frame, ≤480px wide JPEG).
- Produces: `pipeline.process_entry(entry_id, *, stt, repo) -> dict` — idempotent on `(entry_id, input_hashes)`: assemble segment list from repo → extract audio to `JournalPaths.audio_path` → `transcribe_with_timestamps` → store transcript JSON + plain text + model id via `mark_transcript` → thumbnail → set `transcript_status=done`. Any failure leaves `transcript_status=pending` with the error recorded, never a partial `done`. `pipeline.run_pending(repo, stt, limit=5) -> int` drains oldest `server_verified`+`pending` first.
- Produces: workflow step `JournalPipelineStep` (`type="journal_pipeline"`, optional `limit`) calling `run_pending` with injected stt — the scheduler seam Tasks 4 and 12 reuse.

- [ ] Write failing tests with a fake whisper binary (fixture script emitting canned JSON for a canned WAV) and ffmpeg absent-case skipped via `shutil.which` guard: timestamps parse into sorted words; `process_entry` twice with same inputs is a no-op second time (same transcript row version); stt raising → status stays `pending`, error recorded; `transcribe()` legacy behaviour unchanged (existing voice tests must pass untouched).
- [ ] Run tests, confirm red. Run the host whisper-cli flag probe; note the verified flag in the test.
- [ ] Implement STT extension + media + pipeline + step. Model choice: measure `ggml-base.en` vs `small.en` on a 60 s journal-style fixture on the host, pick by measured accuracy/time, record the choice + numbers in the commit body (spec §13).
- [ ] Run journal + voice tests + ruff; commit.

### Task 4: Summary, memory write, crisis handling, FTS population

**Files:**
- Create: `apps/orchestrator/app/journal/llm.py`, `apps/orchestrator/app/journal/summary.py`, `apps/orchestrator/app/journal/crisis_resources.py`
- Modify: `apps/orchestrator/app/journal/pipeline.py` (summary stage), `apps/orchestrator/app/db/repositories/journal.py` (FTS inserts inside `mark_transcript`/`mark_summary`)
- Test: `apps/orchestrator/tests/test_journal_summary.py`

**Interfaces:**
- Consumes: provider dispatch exactly as `LlmStep.execute` (`app/workflows/steps.py:390-465`): `generate_text` → `stream_chat` → `chat` → callable, with `TextRequest`/`ChatRequest` from `app/providers/base.py`. The provider is *injected* by the caller (same injection point workflows use) — pipeline code never constructs providers itself.
- Produces: `llm.complete_text(provider, prompt: str) -> str` (async) implementing that dispatch order once, reused by Tasks 4 and 9.
- Produces: `summary.summarize_entry(entry_id, *, repo, provider, memory_tools) -> dict` returning `{summary, crisis_flag, memory_ref}`:
  - Prompt asks for JSON `{facts[], people[], open_loops[], verbatim_quote, mood_language, crisis_flag: bool}` from transcript text only.
  - Crisis rules enforced server-side after parse: if `crisis_flag` → drop `verbatim_quote`, strip crisis content from the memory-bound text (rebuild memory text from non-crisis fields only; if nothing non-crisis remains, write no memory and `memory_ref=None`), set entry `crisis_flag`.
  - Normal path: memory text = rendered summary (facts/people/open loops/quote/mood), written via `MemoryTools.memory_journal(user_id, text, source="journal", source_ref=f"journal:{entry_id}")` (existing signature at `app/memory/tools.py:134`, confidence 0.6, unconfirmed — unchanged).
  - `mark_summary` persists summary JSON + `memory_ref` + `crisis_flag`, and upserts the FTS row (transcript + summary together).
  - Provider unreachable/invalid JSON → `summary_status=pending` with error recorded; entry stays searchable by transcript (Task 3 already FTS-indexed transcript alone via `mark_transcript`).
- Produces: `crisis_resources.RESOURCES_TEXT` — a short support-resources block the builder populates and verifies at build time for the user's locale; the field, not specific numbers, is fixed by this plan.

- [ ] Write failing tests with a fake provider (canned JSON responses, and a raising provider): normal entry → memory written once with `kind=journal`/`source_ref`, FTS finds both transcript word and summary word; crisis fixture → entry flagged, memory text contains neither the crisis quote nor crisis passage (assert substrings absent), resources text non-empty; provider raises → `summary_status=pending`, no memory row, retry succeeds; invalid JSON → pending, no crash.
- [ ] Run tests, confirm red.
- [ ] Implement. Extend `pipeline.process_entry(entry_id, *, stt, repo, provider=None, memory_tools=None)`: when provider+memory_tools are supplied and transcript is `done`, run the summary stage in the same call (same idempotency discipline); when omitted, summary stays `pending` (Tasks 1–3 remain testable standalone). `JournalPipelineStep` passes its injected provider and obtains `MemoryTools` from the same construction site the agent tool wiring uses (grep the existing `MemoryTools(` construction in `app/main.py`/agent wiring and reuse that instance — do not invent a second registry).
- [ ] Run journal tests + memory tests + ruff; commit.

### Task 5: Web capture core + laptop OPFS vault + sync uploader

**Files:**
- Create: `src/lib/journal/types.ts`, `src/lib/journal/capture.ts`, `src/lib/journal/vault.ts`, `src/lib/journal/uploader.ts`, `src/lib/journal/api.ts`
- Test: `src/lib/journal/capture.test.ts`, `src/lib/journal/vault.test.ts`, `src/lib/journal/uploader.test.ts`

**Interfaces:**
- Produces (types): `JournalSegmentMeta {seq, segmentId, startedWallIso, mime, bytes}`, `SealedSegment {meta, blob}`, `SessionState` (`recording|on_device|syncing|server_verified|offloaded`), `JournalSessionRecord {..., segments: JournalSegmentMeta[], syncState, transcriptStatus}`.
- Produces (capture): `selectRecorderMimeType(isSupported: (m: string) => boolean): string` (preference order `video/webm;codecs=vp9,opus`, `video/webm;codecs=vp8,opus`, `video/webm`, `video/mp4`); `class SegmentRecorder { constructor(mediaStream, opts {segmentSeconds: 30, flushMs: 5000, recorderFactory}) ; start(); pause(); resume(); stop(): Promise<SealedSegment[]>; onSegment(cb) }` — recorder is stop/started per sealed segment via the injected factory (prod: `new MediaRecorder(stream, {mimeType, videoBitsPerSecond: 1_100_000, audioBitsPerSecond: 64_000})`), chunks flushed to the open segment at 5 s. `recorderFactory` injection is mandatory so tests run without a real camera.
- Produces (vault): `interface JournalVault { putSegment(sessionId, seg): Promise<JournalSegmentMeta>; listSessions(): Promise<JournalSessionRecord[]>; getSession(id); markSynced(sessionId, seqs); clearBackedUp(sessionId, seqs); deleteSession(id); totalBytes(): Promise<number> }` and `class OpfsJournalVault implements JournalVault` (reuse/wire `src/lib/storage/opfs-worker.ts`; per-session directory + `manifest.json` rewritten atomically via tmp+rename where OPFS allows, else full rewrite). Cap constant `LAPTOP_VAULT_CAP_BYTES = 15 * 1024**3`; `putSegment` at cap throws `VaultFullError` carrying current bytes — callers seal-and-stop, never evict un-backed-up segments.
- Produces (uploader): `class JournalUploader { constructor(deps {vault, api, hashSha256, now, random}) ; syncSession(id): Promise<{ackedSeqs, complete: boolean}>; syncAll(): Promise<void> }` and `class CircuitBreaker { failures; allow(): boolean; recordSuccess(); recordFailure() }` (3 failures → open 60 s in tests via injected clock; prod constant 5 min — spec §6.3, test uses the injected value). Flow per segment: HEAD probe (Task 2) → skip if `stored_bytes` equals local size → PUT with `X-Segment-Id`/`X-Sha256` (SHA-256 via `crypto.subtle.digest` over the blob) → markSynced → POST complete last. Backoff: 1s/2s/4s… capped 15 min with jitter (`random` injected); 4xx (except 401/403 re-pair hint surfaces) stops that session without poison-looping others. Locally deleted session ids are kept in a vault tombstone list the uploader checks before every session (Review Focus #5: deleted entry must never re-upload).
- Produces (api): typed wrappers for every Task 2 endpoint using `resolveCoreBaseUrl` (`src/lib/core/config.ts`) + device token, mirroring `src/lib/movement/api.ts` conventions.

- [ ] Write failing tests: mime preference order; recorder seals standalone segments at 30 s with flush callbacks at 5 s (fake recorder factory + fake timers); vault put/list/get round-trip on the existing OPFS test doubles (fallback: in-memory OPFS shim as in `opfs-worker` tests) and `VaultFullError` at cap with no segment evicted; uploader: HEAD-hit skip, PUT with correct `X-Sha256`, complete-last ordering, circuit opens after 3 failures and half-opens after cooldown, tombstoned session never PUT, **`test_uploader_never_reuploads_deleted_entry`**, and **`test_device_copy_cleared_only_after_backup_verified`** (server list state without `backup_verified_at` → copy retained across syncs; with it → `clearBackedUp` fires — acceptance §14.8 at unit level).
- [ ] Run: `npx vitest run src/lib/journal` — expected FAIL.
- [ ] Implement types/capture/vault/uploader/api.
- [ ] Run journal tests + `npx tsc --noEmit`; commit.

### Task 6: Journal UI — record screen, list, detail, settings

**Files:**
- Create: `src/app/journal/page.tsx`, `src/app/journal/record/page.tsx`, `src/app/journal/[entryId]/page.tsx`
- Create: `src/components/journal/RecordScreen.tsx`, `src/components/journal/JournalList.tsx`, `src/components/journal/EntryDetail.tsx`, `src/components/journal/StateBadges.tsx`
- Create: `src/lib/journal/prompts.ts` (rotating prompt copy from spec §5)
- Modify: navigation entry point — wherever `/movement` is linked (grep `href="/movement"`), add `/journal` the same way
- Test: `src/components/journal/JournalList.test.tsx`, `src/components/journal/RecordScreen.test.tsx`, `src/app/journal/journal-pages.test.tsx`

**Interfaces:**
- Consumes: Task 5 `SegmentRecorder`, vault (OPFS impl; native swaps in behind the same interface in Task 7 via `selectJournalVault()` — create that selector here in `src/lib/journal/vault-facade.ts`, returning OPFS until Task 7 registers the native impl), `JournalUploader`, Task 2 api client; `usePersistentStorage`/`StorageStatus` patterns for the quota surface; `navigator.storage.persist()`/`estimate()` via existing `src/lib/storage/persistence.ts`.
- Produces: Record screen per spec §5 — secure-context guard first (`window.isSecureContext` + `getUserMedia` presence; honest error copy if opened over plain HTTP, Task 7/§14.10), live preview, prompt chip with dismiss, camera-cover toggle (audio-only stream: request `video:false` on toggle — implement as stream rebuild before start, disabled mid-take), Record/Pause/Stop, elapsed timer, wakeLock acquire/release, `visibilitychange` → Save partial/Discard/Continue sheet, <10 s recording → Discard? prompt, 60 s silence soft warning (wired by Task 8's tap module — Task 6 ships without it; do not build a second VAD here), Done sheet with energy 1–10 + mood 1–5 optional.
- Produces: List page grouped by calendar day (phone+laptop sessions separate, never merged), per-entry thumbnail/date/summary/state badges (exact §6.4 vocabulary; transcript dot separate), only-on-this-device counts (`N days (X MB)`) with the §6.2 nag thresholds (silent ≤2 days, gentle >3 days or >500 MB, persistent >7 days or >1 GB), search box wired to Task 2 `/search`. (The on-this-day section lands in Task 11; Task 6 is list/record/detail/search/settings only.)
- Produces: Entry detail — `<video>` with Range streaming from Task 2 media endpoint, clickable word-timestamp transcript (click seeks), summary block, crisis resources block iff `crisis_flag`, energy/mood display, Delete entry with confirm (copy: "also removed from backup and YouTube within 7 days"), states including "deletion pending backup purge".
- Produces: Settings surface (in list page header or detail — builder follows existing settings patterns): reminder time + timezone (PUT Task 2 settings), two distinct toggles with exact-consent copy — **Live listening while recording** (Task 8, default off, persisted locally) and **Nightly summary** (read-only explainer: uses your configured provider; turning live listening off does not stop summaries), vault usage/cap display, Rotate calendar token button (calls Task 2 rotate, shows token once).

- [ ] Write failing tests: secure-context error renders instead of record button when `getUserMedia` is undefined; record flow with fake recorder seals segments into an in-memory vault and shows the Done sheet; list grouping + badge vocabulary (server-verified is the only green state); only-on-device banner appears past thresholds and not before; detail transcript click seeks video (`currentTime` set); crisis entry shows resources block, normal entry does not; delete confirm copy mentions backup/YouTube window.
- [ ] Run tests, confirm red.
- [ ] Implement pages/components/prompts + nav link.
- [ ] Run `npx vitest run src/components/journal src/app/journal` + `npx tsc --noEmit` + `npm run build`; commit.

### Task 7: Android native segment store (Tauri plugin) + vault selection

**Files:**
- Create: `src-tauri/plugins/tauri-plugin-journal/` mirroring `tauri-plugin-movement/` structure exactly (`src/`, `android/src/main/java/com/potaeto/journal/`, `permissions/`)
  - `JournalStore.kt` (WAL SQLite: `sessions`, `segments(seq, path, sha256, bytes, state, acked, backup_cleared)` keyed by `(session_id, seq)` `CONFLICT_IGNORE`; serialized access; `wal_checkpoint(TRUNCATE)` on delete — cloned from `MovementStore.kt`)
  - `JournalPlugin.kt` (commands below; `load()` → `recover()` + enqueue pending sync signal to JS)
  - `JournalBootReceiver.kt` (clone `BootAndClockReceiver`: `BOOT_COMPLETED`/`MY_PACKAGE_REPLACED`/time-change → re-arm reminder (Task 9 registers the alarm) + recovery scan)
- Modify: `src-tauri/capabilities/mobile.json` (+ `default.json` if movement is listed there too — mirror wherever movement appears)
- Create: `src/lib/native/journal.ts` (bridge mirroring `src/lib/native/movement.ts`: `JOURNAL_COMMANDS` map `plugin:journal|<cmd>`, typed errors `unavailable`/`unconfigured`, config hand-off from `localStorage['potaeto_core_url']`/`potaeto_device_token`)
- Modify: `src/lib/journal/vault-facade.ts` (created in Task 6; `selectJournalVault()` now returns the native impl when `isTauri()` + bridge loads, else OPFS — Task 6's record screen already consumes the facade, so no rewiring needed)
- Test: `src/lib/native/journal.test.ts`; Kotlin: follow the movement plugin's existing JVM test setup (same directory pattern) for store recovery tests

**Interfaces:**
- Produces plugin commands: `configure {baseUrl, token}`, `seal_segment {sessionId, seq, segmentId, fileName, mime, startedWallIso, bytes: number[]} -> {sha256, bytes, path}`, `list_sessions -> JournalSessionRecord[]`, `get_session`, `mark_acked {sessionId, seqs}`, `clear_backed_up {sessionId, seqs}` (deletes files, keeps tombstone rows), `delete_session`, `recover -> {adopted, dropped, partial}`, `export_session {sessionId} -> {path}`, `schedule_reminder {hour, minute, timezone}`, `cancel_reminder`.
- Produces: `NativeJournalVault implements JournalVault` (Task 5 interface) in `src/lib/journal/vault-native.ts`, delegating every op to the bridge; cap `PHONE_VAULT_CAP_BYTES = 1 * 1024**3` enforced in `seal_segment` native-side (`VaultFullError`-equivalent JS error) so a dead WebView cannot overflow it.
- Recovery semantics (spec §6.1): write `seg-NNN.part` → `FileDescriptor.sync()` → stream SHA-256 → rename `seg-NNN.seg` → manifest row insert; `recover()` discards stale `.part` (older than the open segment), adopts sealed files missing manifest rows by hashing them, marks truncated tails `recovered_partial`/`dropped`, returns counts the UI surfaces verbatim.

- [ ] Write failing tests: TS bridge command names/payloads + unavailable-outside-Android behaviour (mirror `movement.test.ts`); Kotlin store tests: seal→list round-trip, duplicate seq ignored, recover adopts orphan sealed file and drops stale `.part`, cap refusal leaves existing segments untouched.
- [ ] Run tests, confirm red.
- [ ] Implement plugin + bridge + facade wiring. Build check: `npm run build && npx tauri android build --debug --target aarch64 --apk` (existing repo command).
- [ ] Run vitest native tests + gradle plugin tests + `tsc`; sideload APK and run the §14.1 device check: record, kill app mid-segment, reopen → "Recovered to last sealed segment", loss ≤30 s. Commit (exclude build outputs).

### Task 8: Live helper — audio tap, gating, bubble endpoint, overlay UI

**Files:**
- Create: `src/lib/journal/liveTap.ts`, `src/lib/journal/liveBubble.ts`, `src/components/journal/BubbleOverlay.tsx`
- Create: `apps/orchestrator/app/journal/live.py`
- Modify: `apps/orchestrator/app/api/journal.py` (`POST /live-bubble`), `apps/orchestrator/app/main.py` only if a separate router is chosen (prefer same router)
- Modify: `src/components/journal/RecordScreen.tsx` (overlay + pill), `src/lib/journal/capture.ts` (expose the live `MediaStream` to the tap — no second `getUserMedia`)
- Test: `src/lib/journal/liveTap.test.ts`, `src/lib/journal/liveBubble.test.ts`, `apps/orchestrator/tests/test_journal_live.py`, `src/components/journal/BubbleOverlay.test.tsx`

**Interfaces:**
- Produces (client tap): `attachLiveTap(stream: MediaStream, opts {onChunk: (wav: Blob) => void, silenceMs?: 1500, minSpeechMs?: 8000, maxChunkMs?: 12000}): {detach(): void}` — one `AudioContext.createMediaStreamSource(stream)`, RMS VAD reusing `hands-free-controller.ts` thresholds (import its constants/helpers; if not exported, extract a shared util in this task without changing chat behaviour and cover with existing hands-free tests), ScriptProcessor fallback path mirroring `streaming-stt.ts`, **never stops tracks it does not own**.
- Produces (client gate): `class LiveBubbleGate { constructor(deps {now, transcribeChunk, askServer}) ; consider(chunkText): Promise<Bubble|null>; noteEngagement(); reset() }` encoding §7.3 exactly: first ≥75 s, ≥60 s apart, ≥25 new words/pause, 1 in flight (stale >20 s dropped by watermark), backoff ×2 on two ignores, category auto-mute, engaged = ≥8 s speech within 45 s. `askServer` posts to Task 8 endpoint; `transcribeChunk` posts WAV to the existing `/v1/voice/transcribe` (audio stays on the user's host).
- Produces (server): `live.py: async def make_bubble(*, repo, provider, memory_tools, payload) -> dict` — payload `{session_id, user_id(from auth), transcript_tail, bubbles:[{category,text,engaged}], muted_categories[]}`; memory nodes fetched ≤3 once per `session_id` via `MemoryTools.memory_search`, cached in a TTL dict (10 min); prompt per spec §7.2; output validated (JSON parse, ≤15 words, category allowlist, token-overlap dedupe >0.6 vs last 6 → `{"action":"skip"}`); incoherent/short input → `skip` before any LLM call. Endpoint `POST /live-bubble` requires device auth like voice routes.
- Produces (UI): `BubbleOverlay {bubbles, onDismiss, onPin, onMuteCategory}` — bottom-corner, no focus theft, no TTS anywhere; pill toggle reflects/persists `localStorage['potaeto_journal_live_helper']` (absent = OFF first run, §10/§7.4); OFF disconnects the tap (no PCM leaves device — asserted in test by spying fetches), aborts in-flight via generation counter. On stop, engaged+pinned pairs POST to `POST /sessions/{id}/live-bubbles` (Task 2) for the summary stage; ignored bubble texts never leave the session record.

- [ ] Write failing tests: gate cadence/backoff/max-5 (fake clock); tap chunking on synthetic PCM (silence→speech→silence emits one chunk ≥8 s; 12 s ceiling cuts mid-speech); detach never stops shared tracks; server: `skip` on short/garbled tail without provider call, bubble ≤15 words, dedupe rejection, memory fetched once across 3 calls same session, crisis text → `skip`; **client OFF → zero fetches during a fake recording** (§14.6).
- [ ] Run tests, confirm red.
- [ ] Implement tap + gate + endpoint + overlay + record-screen wiring.
- [ ] Run journal/live/voice/hands-free suites + `tsc`; commit.

### Task 9: Reminders — Telegram deep link, ICS feed polish, Android scheduled alarm

**Files:**
- Modify: `apps/orchestrator/app/api/journal.py` (ICS already landed in Task 2; add `GET /settings` defaults), `apps/orchestrator/app/config.py` if `journal_public_url` needs a workflow-visible accessor
- Create: `apps/orchestrator/app/journal/reminders.py` (scheduler workflow definition text/link builder)
- Modify: `src/lib/journal/reminders.ts` (create), `src/components/journal/RecordScreen.tsx` (first-run permission/exemption explainer link), `src-tauri/gen/android/app/src/main/AndroidManifest.xml` (VIEW intent-filter: scheme `potaeto`, host `journal`, path `/record`; `SCHEDULE_EXACT_ALARM` permission), `src-tauri/gen/android/app/src/main/java/com/potaeto/app/MainActivity.kt` (intent → route `#/journal/record` via existing webview-recovery pattern)
- Test: `apps/orchestrator/tests/test_journal_reminders.py`, `src/lib/journal/reminders.test.ts`

**Interfaces:**
- Consumes: scheduler `NotifyStep` (`type="notify"`, `app/workflows/steps.py:544`) — the daily job is a workflow whose notify text contains both links: phone `potaeto://journal/record` and laptop `<journal_public_url>/journal/record`. Deep-link routing into Next static export: record page must accept initial-route from the intent (hash route `#/journal/record` read on mount — builder verifies against the app's current routing in `MainActivity`/webview recovery and follows that mechanism, not a new one).
- Produces: `reminders.build_daily_workflow(settings) -> dict` (JSON workflow: `notify` step at `reminder_time` in `timezone` via the scheduler's existing cron/timezone handling — builder follows how existing daily jobs declare schedules; do not invent a new scheduler).
- Produces (client): `scheduleDailyReminder(timeHHMM, tz): Promise<void>` using the installed `@tauri-apps/plugin-notification` `Schedule` API (`every`/`at` with `allowWhileIdle` per the installed `.d.ts` — verify against `node_modules/@tauri-apps/plugin-notification/dist-js/index.d.ts`) + native `schedule_reminder` (Task 7) as the boot-rearm source of truth; `requestExactAlarmExemption()` opens the system settings via the plugin's existing settings-target pattern (`src/lib/native/movement.ts` `openSystemSettings` analog). Web/PWA fallback: `Notification.requestPermission` + a notice that closed-browser reminders need the phone app or calendar.
- Missed-day copy constants (one next-morning nudge, compassionate streak) live in `reminders.ts`/`reminders.py` shared strings — builder keeps wording identical on both sides where both render it.

- [ ] Write failing tests: workflow dict contains correct local time/tz and both links; ICS `DTSTART;TZID=` matches settings tz; token rotation invalidates the old token; client schedule computation (next 21:30 local, DST-naive-safe using stored tz via `Intl`); Android intent-filter present in manifest + scheme resolves to the record route (instrumented/robolectric-level test if the repo has one for movement intents, else a manifest-assertion test in the plugin suite).
- [ ] Run tests, confirm red.
- [ ] Implement workflow registration (seeded-disabled until settings saved, following existing job seeding), ICS is already live from Task 2 — here just verify + docs line in settings UI, client scheduling, manifest/MainActivity deep link.
- [ ] Run backend + web tests + `tsc` + APK build; device-check §14.15 (Telegram tap on phone opens app record screen). Commit.

### Task 10: Nightly jobs — YouTube offload, offsite backup, tombstones, pruning

**Files:**
- Create: `apps/orchestrator/app/journal/offload.py`, `apps/orchestrator/app/journal/backup.py`, `apps/orchestrator/app/journal/offload_smoke.py` (`__main__`: upload → verify → delete one tiny generated test video via `GoogleYtClient`; the user-run acceptance tool for §10.9)
- Create: `deploy/potaeto-journal-offload.service`, `deploy/potaeto-journal-offload.timer`, `deploy/potaeto-journal-backup.service`, `deploy/potaeto-journal-backup.timer` (mirror existing user units in `deploy/`; `OnCalendar` nightly + `RandomizedDelaySec`, `Persistent=true`)
- Create: `modules/journal/docs/setup.md` (user checklist, §8.2/§10.9)
- Modify: `apps/orchestrator/pyproject.toml` (add `boto3`, `cryptography`, `google-api-python-client` to project dependencies; `uv lock`/`pip` per repo convention)
- Test: `apps/orchestrator/tests/test_journal_offload.py`, `apps/orchestrator/tests/test_journal_backup.py`

**Interfaces:**
- Produces: `offload.YtClient` protocol `{upload_private(path, title) -> video_id: str; verify(video_id) -> dict{status, privacy, duration_sec}; delete(video_id) -> None}` and `offload.GoogleYtClient(client_id, client_secret, refresh_token)` (real impl via `googleapiclient.discovery.build("youtube","v3", credentials=…)` resumable `videos.insert` with `privacyStatus="private"` set explicitly; `verify` via `videos.list(part="status,contentDetails")`).
- Produces: `offload.drain(repo, paths, yt: YtClient, *, max_bytes_per_run) -> dict` — oldest `server_verified` + `offloaded_at IS NULL` first; per entry: upload (title = capture date only) → verify processed+private+duration matches ffprobe/`complete` duration → `mark_offloaded(video_id)`; any failure leaves the entry queued, never deletes local. `offload.prune_local_videos(repo, paths) -> list[entry_id]` — pure trigger first: `should_prune(journal_video_bytes, fs_used_fraction)` (≥180 GB or ≥0.70) and candidate selection (verified-offloaded only, exclude newest 12 months by `captured_at`, oldest first, stop at ≤0.65 projected); deletes files only, DB rows/audio/transcripts untouched.
- Produces: `backup.build_entry_bundle(repo, paths, entry_id) -> Path` (staging dir: audio, transcript JSON+txt, summary JSON, manifest JSON with segment hashes, DB row JSON, `youtube_video_id` if any) → `backup.encrypt_bundle(bundle_dir, key_file) -> bytes` (Fernet, key from `journal_backup_key_file`, mode `0600`) → `backup.upload_entry_bundle(s3, bucket, entry_id, data: bytes)` to prefix `journal-backup/<entry_id>/<bundle_sha256>.enc` (per-entry objects — the ≤7-day purge granularity, §10.8) → `backup.verify_entry_bundle(s3, bucket, entry_id, sha)` (head + decrypt manifest hash compare) → `repo.mark_backup_verified(entry_id)` **only after verify**. `backup.purge_entry(s3, bucket, entry_id)` deletes the prefix (tombstone drain).
- Produces: `backup.drain(repo, paths, s3_factory) -> dict` (entries `server_verified` + not backup-verified, oldest first) and `tombstones.drain(...)` inside offload/backup modules: `youtube` tombstones via `YtClient.delete` + verify-gone (404 on list), `backup` tombstones via `purge_entry`; a tombstone is marked done only on verified completion. Job order nightly: offload drain → tombstones → backup drain → prune (spec §8.3 window minimisation).
- `modules/journal/docs/setup.md` checklist (user-executed, browser-only steps): create/designate the dedicated Google account; create the API project; publish the OAuth consent screen; run the builder's one-off `python -m app.journal.offload_smoke` (test private upload + verify + delete against the builder-provided smoke entry); place tokens in the `0600` env file at the documented placeholder paths; generate the backup key with the documented command and record it in the user's password manager; revoke-on-suspicion steps. Placeholders only — no real values, per repo rules.

- [ ] Write failing tests with fake `YtClient`/fake S3 (in-memory dict): drain uploads oldest-first, marks offloaded only after verify passes (verify-fail entry stays queued, local file intact); `should_prune` truth table (179 GB/69% → False; 180 GB → True; newest-12-months excluded even under pressure); backup: entry marked verified only after read-back, tampered bundle fails verify and does not mark; tombstone drain: youtube delete verified before done, backup purge removes prefix; encrypt/decrypt round-trip with a test key file.
- [ ] Run tests, confirm red.
- [ ] Implement clients/jobs/units/checklist; add deps and regenerate lockfile per repo convention; run the offload smoke against mocks only (real-account smoke is the user's §10.9 step).
- [ ] Run journal tests + ruff + `scripts/check-pii.sh`; commit. Note in commit body: real-environment acceptance (§14.8–9) pending user checklist completion.

### Task 11: On-this-day, search polish, vault export

**Files:**
- Modify: `apps/orchestrator/app/db/repositories/journal.py` (add `recent_summary` beside Task 1's `on_this_day`), `src/app/journal/page.tsx` (on-this-day section), `src/components/journal/JournalList.tsx`
- Create: `src/lib/journal/export.ts`
- Test: `apps/orchestrator/tests/test_journal_on_this_day.py`, `src/lib/journal/export.test.ts`

**Interfaces:**
- Produces: `JournalRepo.recent_summary(user_id) -> dict|None` — last entry ≤8 days ago for the weekly card (`on_this_day(user_id, month_day)` itself landed in Task 1; this task adds the recency query). API already exposed in Task 2 (`GET /on-this-day`); UI renders date + summary line + thumbnail from the media endpoint.
- Produces: `export.ts: exportSession(vault, sessionId): Promise<{fileName: string, blob: Blob}>` for the browser vault (manifest JSON + segments concatenated per segment as separate downloads if a zip lib is not already a dependency — check `package.json` first; do not add a dependency for this alone). Android path exists via Task 7 `export_session` → user-visible path shown in UI (builder follows how movement export surfaces files today; if none, show the app-private path + copy instructions).

- [ ] Write failing tests: on-this-day excludes same-year and today, respects tz-supplied local date near midnight; export produces manifest with hashes matching segments (web path, in-memory vault).
- [ ] Run tests, confirm red.
- [ ] Implement repo query + UI section + export.
- [ ] Run backend + web tests + `tsc` + build; commit.

### Task 12: End-to-end verification, deployment wiring, rollout checklist

**Files:**
- Create: `modules/journal/docs/rollout.md` (operator checklist: migrate, seed reminder workflow, enable timers, device checks — placeholders only, no host specifics beyond what `deploy/README.md` already documents)
- Modify: `deploy/README.md` (journal units table), `docs/archive/legacy-mvp/deployment-render.md` only if it still enumerates services the rollout touches (builder checks; skip otherwise)
- Test: none new — this task is the §14 acceptance pass

**Interfaces:**
- Consumes: Tasks 1–11 complete. Produces: a deployed, verified journal on the core host + passing §14 checklist recorded in the rollout doc's evidence section (commit hashes, test output summaries — no secrets).

- [ ] Run full suites: `cd apps/orchestrator && python -m pytest tests/test_journal*.py tests/test_voice*.py tests/test_movement*.py -q`, `ruff check app/journal app/api/journal.py`; `npx vitest run src/lib/journal src/components/journal src/lib/native/journal.test.ts`, `npx tsc --noEmit`, `npm run build`, `bash scripts/check-pii.sh`.
- [ ] Device/acceptance pass against §14 criteria 1–15 in order, recording pass/fail + evidence per criterion in `modules/journal/docs/rollout.md`: kill-recovery (1), core-host-offline day (2), corrupt-byte reject (3), Whisper-down queue (4), 507 disk guard (5), live-helper OFF = zero live traffic (6), vault caps (7), backup-verify-before-device-clear (8), mocked YouTube acceptance (9) with real acceptance gated on the §10.9 user checklist, laptop tunnel-HTTPS recording (10), suites green (11), summary-with-helper-off (12), crisis fixture (13), delete propagation (14), Telegram deep link (15).
- [ ] Deploy per `deploy/README.md` patterns: rsync orchestrator + web export, restart core/voice units, install journal timers (`systemctl --user daemon-reload && enable --now` the offload/backup timers), run migration on the real DB with a pre-deploy backup verified restorable (follow the existing deploy backup convention).
- [ ] Smoke on the real deployment: record a 2-minute test entry from phone and laptop, confirm both reach `server_verified`, transcript + summary land, memory journal node exists, FTS search finds it; then delete the test entry and confirm tombstones drain (mocked YT until user checklist).
- [ ] Commit rollout evidence; do not push unless the user asks.

## Self-review notes (coverage)

- Spec §5 capture UX → Tasks 5–6. §6 vault/sync/states → Tasks 1–2, 5, 7. §7 live helper → Task 8 (+ endpoint stub in Task 2). §8.1 pipeline/summary/crisis → Tasks 3–4. §8.2 YouTube → Task 10. §8.3 backup/device-clear/delete → Tasks 1–2 (fields/tombstones), 5–7 (clearing), 10 (jobs). §9 reminders → Tasks 2 (ICS/settings), 9 (workflow/alarm/deep link). §10 decisions → encoded in Global Constraints + per-task interfaces. §11 data model → Task 1. §14 criteria → Task 12 checklist mapped criterion-by-criterion, with unit/device tests pinned in owning tasks. §15 phasing → task order 1–12. Open builder-discretion items (spec §13) are assigned: whisper flag/model (Task 3), recorder segment gaps (Task 5 fake-factory tests + Task 7 device check), ICS token mechanics (Task 2), offsite destination final verification (Task 10, boto3 S3-compatible default), job wiring pattern (Tasks 3/10 use workflow step + systemd timers respectively), bundle granularity (Task 10: per-entry, decided there to satisfy §10.8).
