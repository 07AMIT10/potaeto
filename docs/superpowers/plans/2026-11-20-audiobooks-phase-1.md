# Audiobooks Phase 1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ship a working audiobook library (LibriVox + personal recordings) with streaming, resume, bookmarks, and agent playback control, added on top of release 5 without modifying its feature logic.

**Architecture:** New `app/library/` package (settings, capabilities, storage, probe, ingest, streaming, playback) plus new API routers and repositories. One additive migration `0013_library.sql`. Existing files receive only guarded registration hooks in Task 10.

**Tech Stack:** Python 3.13, FastAPI, SQLite, httpx, Starlette `FileResponse`, pytest; Next.js 16 + React 19 + Vitest.

**Spec:** `docs/superpowers/specs/2026-11-20-audiobooks-phase-1-design.md`

## Global Constraints

- Worktree: `.worktrees/audiobooks`, branch `feat/audiobooks`, cut from `release-5-hardening` (`b0225db`).
- Do not modify release-5 feature logic. Only Task 10 may touch existing files, and only with guarded, additive hooks.
- Migration number is `0013`; migrations are applied in filename order and must be idempotent.
- All timestamps are TEXT UTC (`datetime('now')`); ids come from `new_id(prefix)`.
- Every repository write uses `BaseRepo.write_transaction()`; reads use `fetch_one`/`fetch_all`.
- Never store or return absolute filesystem paths in API payloads.
- No secrets or personal data in code, tests, or fixtures.
- Backend tests: `PYTHONPATH=$PWD <repo>/apps/orchestrator/.venv/bin/python -m pytest -q` from `apps/orchestrator`.
- Baseline: 815 passed, 1 skipped.

## Review Focus

- A missing or renamed audio file must not delete a work or lose progress.
- A Range request must never return 200 with the whole body, and a weak/mismatched ETag must not corrupt seeks.
- A stale client must not rewind another device's newer position.
- A LibriVox re-import must not duplicate works/recordings/chapters/assets.
- A path containing `..`, a symlink, or an unicode NFD collision must not escape the library root.

---

### Task 1: Foundations — settings, capabilities, storage, schema

**Files:**
- Create: `apps/orchestrator/app/library/__init__.py`
- Create: `apps/orchestrator/app/library/settings.py`
- Create: `apps/orchestrator/app/library/capabilities.py`
- Create: `apps/orchestrator/app/library/storage.py`
- Create: `apps/orchestrator/app/db/migrations/0013_library.sql`
- Test: `apps/orchestrator/tests/test_library_settings.py`
- Test: `apps/orchestrator/tests/test_library_capabilities.py`
- Test: `apps/orchestrator/tests/test_library_storage.py`
- Test: `apps/orchestrator/tests/test_library_schema.py`

**Interfaces:**
- Produces: `LibrarySettings`, `library_settings()`, `MediaCapabilities`, `detect_capabilities()`, `LibraryPaths`.

- [ ] **Step 1: Write failing tests**

```python
# test_library_settings.py
def test_defaults_are_safe(monkeypatch, tmp_path):
    monkeypatch.setenv("POTAETO_LIBRARY_DIR", str(tmp_path / "lib"))
    s = library_settings()
    assert s.root == tmp_path / "lib"
    assert s.max_upload_bytes == 2 * 1024**3
    assert s.media_ticket_secret == ""
    assert s.enabled is True

def test_scan_roots_split_on_pathsep(monkeypatch, tmp_path):
    monkeypatch.setenv("POTAETO_LIBRARY_SCAN_ROOTS", f"{tmp_path/'a'}{os.pathsep}{tmp_path/'b'}")
    assert library_settings().scan_roots == (tmp_path / "a", tmp_path / "b")
```

```python
# test_library_capabilities.py
def test_no_binaries_still_probes_via_mutagen(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    caps = detect_capabilities()
    assert caps.ffprobe_path is None
    assert caps.can_probe is (caps.mutagen_version is not None)
    assert caps.can_transcode is False

def test_override_wins(tmp_path):
    fake = tmp_path / "ffprobe"; fake.write_text(""); fake.chmod(0o755)
    assert detect_capabilities(str(fake), "").ffprobe_path == str(fake)
```

```python
# test_library_storage.py
def test_managed_path_rejects_traversal(tmp_path):
    paths = LibraryPaths(tmp_path)
    with pytest.raises(ValueError):
        paths.managed_path("../escape.mp3")
    with pytest.raises(ValueError):
        paths.managed_path("/etc/passwd")

def test_managed_path_accepts_nested(tmp_path):
    paths = LibraryPaths(tmp_path)
    assert paths.managed_path("works/w_1/01.mp3") == tmp_path / "works/w_1/01.mp3"
```

```python
# test_library_schema.py
def test_migration_creates_library_tables(db):
    names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in {"works","recordings","chapters","assets","book_sources","imports",
                  "import_events","listening_progress","bookmarks","playback_state",
                  "playback_commands"}:
        assert table in names
    assert db.execute("SELECT version FROM schema_version WHERE version=13").fetchone()

def test_migration_is_idempotent(db):
    run_migrations(db)
    assert db.execute("SELECT COUNT(*) FROM schema_version WHERE version=13").fetchone()[0] == 1
```

- [ ] **Step 2: Run tests, verify RED**

Run: `pytest tests/test_library_settings.py tests/test_library_capabilities.py tests/test_library_storage.py tests/test_library_schema.py -q`
Expected: import errors / table missing.

- [ ] **Step 3: Implement**

`settings.py`: frozen `LibrarySettings` with env parsing; `library_settings()` via `lru_cache`. Env keys: `POTAETO_LIBRARY_ENABLED`, `POTAETO_LIBRARY_DIR` (default `<db dir>/library`), `POTAETO_LIBRARY_SCAN_ROOTS`, `POTAETO_LIBRARY_MAX_UPLOAD_BYTES`, `POTAETO_LIBRARY_MIN_FREE_BYTES`, `POTAETO_PROBE_TIMEOUT_SEC`, `POTAETO_MEDIA_TICKET_SECRET`, `POTAETO_MEDIA_TICKET_TTL_SEC`, `LIBRIVOX_API_BASE`, `POTAETO_LIBRIVOX_TIMEOUT_SEC`.

`capabilities.py`: resolve explicit env paths (`POTAETO_FFPROBE_PATH`, `POTAETO_FFMPEG_PATH`), then `shutil.which`, then `None`; detect mutagen via `importlib.metadata.version("mutagen")`; `can_probe = bool(ffprobe or mutagen)`.

`storage.py`: `LibraryPaths(root)` with `ensure()` creating `incoming/ works/ tmp/`; `managed_path(rel)` rejects absolute paths and any resolution outside root; `relative(path)` returns POSIX relative; `free_bytes()` via `shutil.disk_usage`.

`0013_library.sql`: create the 11 tables and `works_fts` + triggers exactly as listed in the spec, with `IF NOT EXISTS`, indexes, and a rebuild insert. No changes to existing tables.

- [ ] **Step 4: Run tests, verify GREEN**

Run: `pytest tests/test_library_settings.py tests/test_library_capabilities.py tests/test_library_storage.py tests/test_library_schema.py -q`
Expected: all pass.

- [ ] **Step 5: Run full backend suite**

Run: `pytest -q`
Expected: 815 passed, 1 skipped, plus new tests.

- [ ] **Step 6: Commit**

```bash
git add apps/orchestrator/app/library apps/orchestrator/app/db/migrations/0013_library.sql apps/orchestrator/tests/test_library_*.py
git commit -m "feat(library): add audiobook foundations and schema"
```

---

### Task 2: Repositories

**Files:**
- Create: `apps/orchestrator/app/db/repositories/library.py`
- Create: `apps/orchestrator/app/db/repositories/library_ingest.py`
- Create: `apps/orchestrator/app/db/repositories/listening.py`
- Create: `apps/orchestrator/app/db/repositories/playback.py`
- Test: `apps/orchestrator/tests/test_library_repositories.py`

**Interfaces:**
- `WorkRepo(conn)`: `create`, `get`, `list(q, source, limit, offset)`, `update`, `soft_delete`, `counts`.
- `RecordingRepo(conn)`: `create`, `get`, `list_for_work`, `update_totals`.
- `ChapterRepo(conn)`: `replace_for_recording(recording_id, chapters)`, `list_for_recording`.
- `AssetRepo(conn)`: `upsert(recording_id, chapter_id, variant, source_kind, source_ref, ...)`, `get`, `list_for_recording`, `mark_status`.
- `BookSourceRepo(conn)`: `upsert(source, remote_id, ...)`, `get(source, remote_id)`.
- `ImportRepo(conn)`: `create`, `claim_next(lease_seconds)`, `heartbeat`, `finish`, `fail`, `cancel`, `get`, `list`.
- `ImportEventRepo(conn)`: `append(import_id, kind, payload)`, `after(import_id, seq)`.
- `ProgressRepo(conn)`: `upsert`, `get(user_id, asset_id)`, `recent(user_id, limit)`, `delete`.
- `BookmarkRepo(conn)`: `create`, `list_for_work`, `delete`.
- `PlaybackRepo(conn)`: `upsert_state`, `get_state`, `enqueue_command`, `pending_commands`, `ack_command`, `expire_commands`.

- [ ] **Step 1: Write failing repository tests** covering: work create/get/list FTS; recording totals; chapter replace deletes old rows and inserts ordered; asset unique `(source_kind, source_ref)`; book source idempotent upsert; import claim is single-flight (second claim returns None); event replay order; progress upsert monotonic guard; bookmark soft delete; command expiry.
- [ ] **Step 2: Run tests, verify RED.**
- [ ] **Step 3: Implement the repositories** with `BaseRepo`, `new_id`, `dump_json`, `write_transaction`.
- [ ] **Step 4: Run tests, verify GREEN.**
- [ ] **Step 5: Full backend suite.**
- [ ] **Step 6: Commit** `feat(library): add audiobook repositories`.

---

### Task 3: Probe, personal scan, upload, ingest worker

**Files:**
- Create: `apps/orchestrator/app/library/probe.py`
- Create: `apps/orchestrator/app/library/ingest/__init__.py`
- Create: `apps/orchestrator/app/library/ingest/scan.py`
- Create: `apps/orchestrator/app/library/ingest/upload.py`
- Create: `apps/orchestrator/app/library/ingest/worker.py`
- Test: `apps/orchestrator/tests/test_library_probe.py`
- Test: `apps/orchestrator/tests/test_library_scan.py`
- Test: `apps/orchestrator/tests/test_library_upload.py`
- Test: `apps/orchestrator/tests/test_library_worker.py`

**Interfaces:**
- `ProbeResult(duration_seconds, codec, container, sample_rate, channels, bitrate_kbps, title, artist, album, track, chapters)`.
- `probe_file(path, caps) -> ProbeResult` (ffprobe JSON → mutagen → extension fallback; never raises on missing binaries).
- `scan_roots(roots, *, library_paths, caps) -> ScanPlan` with `groups: list[ScanGroup]`.
- `stage_upload(fileobj, filename, *, settings, paths) -> StagedUpload(path, sha256, bytes)`.
- `LibraryIngestWorker(db, settings, caps).run_once() -> int`, `.run_forever()`.

- [ ] **Step 1: Write failing tests** for: natural sort (`2` before `10`); folder grouping; tag override; hidden/non-audio skipped; unchanged `(mtime,size,sha256)` skipped; upload streams and hashes; oversized upload rejects; probe fallback with no binaries; worker claims one import, writes events, and finishes.
- [ ] **Step 2: RED.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: GREEN.**
- [ ] **Step 5: Full suite.**
- [ ] **Step 6: Commit** `feat(library): add personal recording ingest`.

---

### Task 4: LibriVox adapter

**Files:**
- Create: `apps/orchestrator/app/library/ingest/librivox.py`
- Create: `apps/orchestrator/tests/fixtures/librivox/book_253.json`
- Test: `apps/orchestrator/tests/test_library_librivox.py`

**Interfaces:**
- `LibriVoxClient(http, base_url, timeout)` with `search(title, author, limit, offset)`, `get(remote_id)`.
- `LibriVoxImportAdapter(client, repos).import_book(remote_id) -> ImportResult`.
- Mapping: `sections[]` → chapters ordered by `int(section_number)`; `listen_url` → remote asset; `url_iarchive`/`url_zip_file` → IA identifier; `playtime` → duration; `readers` preserved in `metadata_json`.

- [ ] **Step 1: Write failing tests** with the fixture: 1 work/recording/N chapters/N assets; re-import no-op; upstream error JSON → failed import; missing `sections` retries with `extended=1`; IA identifier fallback chain.
- [ ] **Step 2: RED.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: GREEN.**
- [ ] **Step 5: Full suite.**
- [ ] **Step 6: Commit** `feat(library): add LibriVox import adapter`.

---

### Task 5: Media tickets and streaming

**Files:**
- Create: `apps/orchestrator/app/library/media_token.py`
- Create: `apps/orchestrator/app/library/streaming.py`
- Test: `apps/orchestrator/tests/test_library_media_token.py`
- Test: `apps/orchestrator/tests/test_library_streaming.py`

**Interfaces:**
- `MediaTicketSigner(secret, ttl_seconds)`: `issue(asset_id, user_id, device_id) -> str`, `verify(token) -> dict`.
- `local_media_response(path, mime, etag)` → `FileResponse`.
- `remote_media_response(asset, request, http)` → `StreamingResponse` forwarding `Range`/`If-Range`, stripping `Set-Cookie`.

- [ ] **Step 1: Write failing tests** for ticket issue/verify, expiry, tamper, wrong asset; local Range `bytes=0-1023` → 206 + `Content-Range`; suffix range; 416; `If-Range`; remote proxy forwards Range, returns 206, follows 302, 404 → 410.
- [ ] **Step 2: RED.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: GREEN.**
- [ ] **Step 5: Full suite.**
- [ ] **Step 6: Commit** `feat(library): add media tickets and range streaming`.

---

### Task 6: Library API

**Files:**
- Create: `apps/orchestrator/app/api/library.py`
- Create: `apps/orchestrator/app/api/library_media.py`
- Create: `apps/orchestrator/app/api/library_imports.py`
- Test: `apps/orchestrator/tests/test_library_api.py`
- Test: `apps/orchestrator/tests/test_library_api_imports.py`

**Interfaces:** endpoints exactly as the spec lists; all device-authenticated except `/media/{id}` (ticket or device); standard error envelope; 507 mapped to `insufficient_storage`.

- [ ] **Step 1: Write failing tests** for 401, list/detail shapes, 404, pagination, PATCH validation, status capabilities, ticket issuance, import create/scan/upload, events replay/SSE.
- [ ] **Step 2: RED.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: GREEN.**
- [ ] **Step 5: Full suite.**
- [ ] **Step 6: Commit** `feat(library): add library API`.

---

### Task 7: Player, progress, bookmarks

**Files:**
- Create: `apps/orchestrator/app/library/playback.py`
- Create: `apps/orchestrator/app/api/library_player.py`
- Test: `apps/orchestrator/tests/test_library_player.py`

**Interfaces:**
- `PlaybackService(repos)`: `state(user_id)`, `put_state(...)`, `enqueue(action, ...)`, `pending(user_id, after)`, `ack(command_id, status)`, `expire()`.
- Command actions: `play|pause|resume|seek|next_chapter|prev_chapter|set_speed`.
- Resume resolution: explicit `position_seconds` → `progress.position_seconds` → chapter start.
- Command TTL 60 s; `no_active_player` when heartbeat older than 90 s.

- [x] **Step 1: Write failing tests** for state upsert, resume resolution, chapter navigation, command expiry, ack idempotency, progress LWW guard.
- [x] **Step 2: RED.**
- [x] **Step 3: Implement.**
- [x] **Step 4: GREEN.**
- [x] **Step 5: Full suite.**
- [x] **Step 6: Commit** `feat(library): add player state and command queue`.

---

### Task 8: Agent tools

**Files:**
- Create: `apps/orchestrator/app/tools/library.py`
- Test: `apps/orchestrator/tests/test_library_tools.py`

**Interfaces:** `LibraryTools(...).as_tool_map()` returning the 7 tools from the spec; each returns `{ok, ...}`; playback tools enqueue exactly one command; no `requires_approval`.

- [x] **Step 1: Write failing tests** for registration, one-command-per-call, `no_active_player` honesty, read-only search, job-runner exclusion.
- [x] **Step 2: RED.**
- [x] **Step 3: Implement.**
- [x] **Step 4: GREEN.**
- [x] **Step 5: Full suite.**
- [x] **Step 6: Commit** `feat(library): add audiobook agent tools`.

---

### Task 9: Frontend library and player

**Files:**
- Create: `src/app/library/page.tsx`, `src/app/library/work/page.tsx`, `src/app/library/add/page.tsx`
- Create: `src/components/library/*` (LibraryGrid, WorkCard, WorkDetail, ChapterList, MiniPlayer, PlayerProvider, ImportPanel, LibriVoxSearch, ScanPanel, UploadForm, ImportStatus)
- Create: `src/lib/library/{types,api,format,player,commands,useLibrary}.ts`
- Test: `src/lib/library/*.test.ts`, `src/components/library/*.test.tsx`

**Interfaces:** reuse `CoreProvider`/`CoreClient`; static export (query params, no dynamic segments); one `<audio>` element; Media Session; 10 s progress throttle + flush on pause/hide.

- [x] **Step 1: Write failing Vitest tests** for API normalization, player next/prev, resume-vs-restart, ticket URL construction, empty/error states.
- [x] **Step 2: RED.**
- [x] **Step 3: Implement.**
- [x] **Step 4: GREEN** (`npm test`, `npm run lint`, `npm run build`).
- [x] **Step 5: Commit** `feat(library): add audiobook PWA UI`.

---


## Implementation notes (2026-11-23, integration/audiobooks)

- Tasks 7/8 and the Task 9 frontend are implemented on the integration branch.
- Player commands are delivered by polling `GET /v1/library/player/commands`
  every 2 s (no SSE command stream in Phase 1); expiry is enforced server-side
  before each poll.
- Task 8 ships the seven spec tools plus `library_seek` and
  `library_set_speed`; the queue and UI already supported both, so the wrappers
  are thin. Playback tools remain unapproved and are excluded from read-only
  background-task profiles.
- The player bridge lives in `PlaybackCommandBridge` and is mounted by
  `PlayerProvider`; `/library` uses the full player shell, and the chat page
  mounts a `renderPlayers={false}` provider so "play my book" works from
  `Ask Po` without rendering a second mini player.
- Actual Task 9 filenames differ slightly from the sketch: player mapping lives
  in `src/lib/library/playback.ts` and the player hook in
  `src/components/library/useLibraryPlayback.ts`.

### Task 10: Additive integration, deploy, E2E

**Files:**
- Modify: `apps/orchestrator/app/main.py` — one guarded include block; no other changes.
- Modify: `apps/orchestrator/app/agent/factory.py` — one guarded `register_library_tools()` call.
- Modify: `deploy/potaeto-core.service` — `Environment=TMPDIR=/opt/potaeto/data/tmp`; optional `ReadOnlyPaths`.
- Modify: `deploy/Caddyfile` — only if SSE stalls; otherwise no change.
- Create: `scripts/smoke-library.sh`
- Create: `docs/runbooks/audiobooks.md`

**Interfaces:** the hooks must be no-ops when `POTAETO_LIBRARY_ENABLED=0`; no release-5 logic changes.

- [ ] **Step 1: Write failing integration test** that creates the app with a temp library dir, calls `/v1/library/status`, and asserts the router is mounted and capabilities are reported.
- [ ] **Step 2: RED.**
- [ ] **Step 3: Add the guarded hooks and deploy config.**
- [ ] **Step 4: GREEN.**
- [ ] **Step 5: Run smoke + PII scan.**
- [ ] **Step 6: Commit** `feat(library): wire audiobooks into the core`.

---

## Execution notes

- M0 = Tasks 1–2; M1 = Tasks 3, 5, 6; M2 = Task 4; M3 = Task 7 + Task 9; M4 = Task 8; M5 = Task 10.
- Commit per task. Do not merge or push `feat/audiobooks` without explicit approval.
- If ffprobe is unavailable, imports still succeed via mutagen/extension fallback; never fail a whole import for one unprobeable file.
