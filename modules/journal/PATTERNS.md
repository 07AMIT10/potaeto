# Self Journal — Patterns

## Implementation patterns

- **Scoped repository methods.** User-facing `JournalRepo` methods take
  `user_id` and return `LookupError`/`None`/`[]` for foreign rows (API maps to
  404). Pipeline/job markers (`mark_transcript`, `mark_summary`,
  `set_entry_media`, `mark_offloaded`, `mark_backup_verified`) address entries
  by id after server verification. Keep new user-facing methods scoped.
- **Atomic uploads.** Stream to `.part` in 1 MiB chunks, flush + `fsync`, hash,
  verify against required 64-hex `X-Sha256`, then `os.replace` to the sealed
  path before recording the row. On failure remove `.part` (partial ranges
  truncate back to the resume offset for `Content-Range`). Never record/ACK
  unverified bytes.
- **Path safety.** Resolve every managed path through `JournalPaths` and reject
  absolute paths, traversal, and symlink escapes. Convert pipeline absolute paths
  to relative before serving.
- **Honest state machines.** Entry state is `receiving`/`server_verified`/
  `deleted`; transcript and summary statuses are separate dots. Duplicate
  segment uploads ACK `duplicate: true`; conflicting seq is 409. Retry attempts
  live in `journal_retry_state`; flip to visible `failed` at the attempt cap
  and retry only after cooldown.
- **Pipeline boundary.** `process_entry` records failures and returns a result
  dict rather than raising. `process_entry_async` uses `asyncio.to_thread` for
  ffmpeg/whisper so the event loop stays responsive. Record errors before
  returning; never leave `transcript_status=done` without stored text.
- **Dedicated journal model.** Resolve summaries and live bubbles through
  `resolve_journal_provider` (settings `journal_provider`/`journal_model`), never
  the stored chat/engine selection.
- **Leak-safe crisis handling + delete guards.** Treat
  `provider_flag OR server scan(transcript)` as crisis: drop quote/overlapping
  items, write no memory, set `crisis_flag`, expose `crisis_resources`; live
  helper skips crisis/incoherent tails. Re-check the entry immediately before
  memory write and before `mark_summary`; abort/retract on delete. `delete_entry` is repeat-safe:
  repeat deletes still retract leaked `journal:<id>` memories without new
  tombstones. Tombstones deliberately have no FK to the entry.
- **Standalone FTS.** `journal_fts` is not content-linked; upsert summary +
  transcript together and delete the row explicitly on entry deletion.
- **Verify before marking offsite state.** Persist YouTube id immediately after
  insert, poll processed, verify explicit `private` + duration before
  `mark_offloaded`. Backup must be read back and manifest-verified before
  `mark_backup_verified` (which allows device clearing). Tombstones complete
  only after remote delete/empty-prefix verification.
- **Standalone nightly CLIs.** Offload/backup open their own DB connection, read
  config via `journal_config`, print setup guidance and exit 0 when
  unconfigured, and isolate per-entry failures. They are not in the FastAPI app.
- **Vault seam.** UI depends on `JournalVault`; selection lives in
  `lib/vault-facade.ts` (Android native, else OPFS). Both vaults persist
  manifests, adopt orphan files on read, never evict un-backed-up data, enforce
  caps with a typed full error, and keep identical record shapes.
- **Client queues and sync.** `JournalUploader` does HEAD → PUT → complete with
  capped exponential backoff + jitter, 3-failure/5-minute circuit breaker,
  re-pair detection on 401/403, and local tombstone checks. Deletes and engaged
  bubbles use durable localStorage queues; never claim server success early.
- **Live gate and mirrored copy.** Keep client cadence constants in
  `liveBubble.ts` and server validation in `live.py` consistent. Reminder deep
  link, nudge text, and copy are mirrored word-for-word between
  `app/modules/journal/reminders.py` and `src/modules/journal/lib/reminders.ts`;
  update both together.

## Security and privacy rules

- Never log/return secrets, OAuth refresh tokens, backup keys, or raw calendar
  tokens (raw ICS token appears only in the rotate response; store only hash).
- Media tickets are minted only by authenticated device routes and bound to
  entry/user/device under kind `journal`; verify kind, entry, and expiry. Resolve
  thumbnail/segment paths inside the journal root.
- No media, frames, or audio go to LLM providers; only transcript text reaches
  the configured journal model. Live-helper OFF truly stops PCM egress,
  requests, and memory fetches.
- Enforce disk reserve and hash/header validation before writing. Run ffmpeg/
  ffprobe/whisper via argument lists, never shell interpolation.
- Public docs/fixtures use neutral placeholders; never commit real
  host/user/device/account data or secrets.

## Testing patterns and pitfalls

- Backend tests use migrated scratch SQLite DBs, `TestClient` + paired-device
  auth, synthetic timestamps, and fake repos/STT/LLM/S3/YouTube clients;
  real-ffmpeg tests skip when ffmpeg is absent. Cover hash mismatch, disk
  reserve, range resume, duplicate ACK, foreign 404, delete/tombstones, crisis
  sanitization, retry cap/cooldown, and race guards.
- Frontend tests inject recorder factories, clocks, streams, vaults, and API
  stubs; wait on UI state rather than fixed delays. Native plugin has Robolectric
  JVM tests under `android/src/test` plus `cargo check`.
- **Pitfalls:** don't edit frozen migrations 0031/0032; don't clear local
  segments on ACK; don't let per-entry pipeline failures raise; don't write
  memory on crisis or after deletion; keep `repo.py`'s direct memory-retraction
  SQL in sync with the memory schema (known boundary exception); don't assume
  ffmpeg is on PATH in production; keep limits in `JournalSettings`.
