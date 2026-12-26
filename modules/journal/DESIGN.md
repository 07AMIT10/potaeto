# Self Journal — Design

## Architecture

- **Backend** (`apps/orchestrator/app/modules/journal/`, mounted at `/v1/journal`
  by `module.py`): `api.py` (routes/ingest/media/settings/ICS), `repo.py`
  (`JournalRepo`), `storage.py` (escape-safe paths), `pipeline.py`/`media.py`
  (ffmpeg + Whisper timestamps), `summary.py` (summary + memory), `live.py`/
  `llm.py` (bubble validation + dedicated journal model), `reminders.py`
  (scheduler jobs), `backup.py`/`offload.py`/`offload_smoke.py` (standalone
  nightly/operator CLIs), and `tools.py` (job-only `journal_missed_day`).
- **Frontend** (`src/modules/journal/`, routes in `src/app/journal/`):
  `RecordScreen` drives `SegmentRecorder` over one `getUserMedia` stream into a
  `JournalVault`; `JournalUploader` syncs segments; `JournalList`/`EntryDetail`
  read/play/export/delete entries; `JournalSettings` manages reminders, live
  listening, and ICS tokens. `JournalDeepLinkNav` is the manifest overlay.
- **Native** (`src-tauri/plugins/tauri-plugin-journal/`): Android Kotlin
  `JournalStore` (WAL SQLite manifest + app-private segment files),
  `JournalBootReceiver` (alarm/boot recovery), and encrypted core config; desktop
  is an unavailable stub. Frontend bridge: `native/journal.ts`.
- **Deploy:** systemd user timers run `python -m app.modules.journal.offload`
  (~02:00) and `python -m app.modules.journal.backup` (~03:00) nightly.

## Data model and migrations

Journal owns core-DB tables from frozen baseline migrations
`apps/orchestrator/app/db/migrations/0031_journal.sql` and
`0032_journal_retry_state.sql`. There is no module migrations directory yet;
new schema changes go in `apps/orchestrator/app/modules/journal/migrations/NNNN_*.sql`.
Never edit applied baseline migrations.

- `journal_entries`: id, `user_id`, `device_id`, `session_id` (unique per
  user/device/session), immutable `captured_at`, `received_at`, timezone fields,
  `duration_sec`, `modality` (`video`|`audio_only`), prompt fields, `energy_1_10`,
  `mood_1_5`, `state` (`receiving`|`server_verified`|`deleted`), `segment_count`,
  `manifest_sha256`, media paths, transcript/summary fields, `crisis_flag`,
  `youtube_video_id`, `offloaded_at`, `backup_verified_at`, `deleted_at`.
- `journal_segments`: entry FK cascade, `seq`, deterministic `segment_id`
  (`deviceId:sessionId:seq`), `sha256`, `nbytes`, `ext`, `path`, `acked_at`;
  unique `(entry_id, seq)`, `(entry_id, sha256)`, `segment_id`.
- `journal_fts`: standalone FTS5 (`entry_id`, `user_id`, `summary`, `transcript`);
  one row per entry, deleted explicitly.
- `journal_live_bubbles`: per-entry bubble `category`, `text`, `engaged`,
  `pinned`, `shown_at`.
- `journal_tombstones`: `entry_id` (no FK), `kind` (`youtube`|`backup`), `state`,
  `youtube_video_id`, attempts/error; unique `(entry_id, kind)`.
- `journal_settings`: per-user key/value (`reminder_time`, `timezone`,
  `ics_token_hash`; only the hash is stored).
- `journal_retry_state`: `(entry_id, stage)` attempts and `last_attempt_at`.

Filesystem layout under the journal root (default `<db_dir>/journal`, or
explicit `settings.journal_dir`):

```
videos/YYYY/MM/<entry_id>/seg-NNN.<ext>[.part]  sealed/in-flight segments
audio/<entry_id>.opus                           extracted 16 kHz mono audio
thumbs/<entry_id>.jpg                           entry thumbnail
```

## Flows and invariants

**Ingest.** `POST /sessions` is idempotent on `(device_id, session_id)` per
user (replay → 200 `duplicate: true`; conflicting `entry_id` → 409).
`PUT .../segments/{seq}` requires a 64-hex `X-Sha256`, rejects with 507 below
the 500 MB disk reserve, streams to `.part` (1 MiB chunks), fsyncs, verifies
hash (mismatch → 422, nothing ACKed), supports `Content-Range` resume, ACKs
identical hashes as `duplicate: true`, rejects conflicting seqs with 409,
atomically renames, records the row, then ACKs `{..., stored_bytes}`.
`POST .../complete` requires seqs `0..segment_count-1` (else 400 with
`missing_seqs`) before setting `server_verified`.

**Pipeline.** `journal.pipeline.v1` invokes `JournalPipelineStep`
(`app/workflows/steps.py`), which calls public `run_pending_async` and resolves
the journal model via `resolve_journal_provider`. Per entry: extract audio,
run `stt.transcribe_with_timestamps`, create a video thumbnail, save media
paths, store transcript + FTS (`transcript_status=done`), then summarise
(`summary_status=done`). Failures record an error and increment
`journal_retry_state`; after 3 failures the visible status is `failed`, retried
after a 1-hour cooldown. Transcript/summary failures never un-done the other
stage. `process_entry_async` runs synchronous transcription in a worker thread.

**Summary and crisis.** The model receives transcript text only and returns
`{facts, people, open_loops, verbatim_quote, mood_language, crisis_flag}`.
Crisis is `provider_flag OR server regex scan of the raw transcript`. On crisis,
the quote and any summary items overlapping crisis sentences are dropped, **no
memory is written**, `crisis_flag` is set, and detail includes
`crisis_resources`. Non-crisis summaries write one memory via
`MemoryTools.memory_journal` (`source="journal"`, `source_ref=journal:<entry_id>`),
deduped by existing ref. Delete-vs-pipeline re-checks abort writes and retract
a just-written memory.

**Live helper.** `POST /live-bubble` resolves the dedicated journal
provider/model (never the chat selection), fetches ≤3 memory nodes once per
`session_id` (10-minute cache), and returns `{"action":"skip"}` or one validated
bubble (allowlisted category, ≤15 words, token-overlap dedupe >0.6). Short,
garbled, or crisis tails skip without a model call; no provider → 503.
`LiveBubbleGate` enforces client cadence (first after 75 s, ≥60 s apart with
ignore backoff to 240 s, ≥25 new words, max 5/session, stale >20 s or overtaken
>15 s dropped). Engaged/pinned bubbles persist via `POST .../live-bubbles`.

**Deletion.** `DELETE /sessions/{entry_id}` (user-scoped, idempotent for an
owned entry) runs one transaction: retract derived memories
(`summary_memory_ref` and `source_ref=journal:<id>`), delete
segments/bubbles/FTS on first delete, soft-delete and scrub transcript/summary/
media fields while keeping the YouTube id/timestamps, and ensure `youtube` and
`backup` tombstones. Entry/segment/audio/thumb files are removed after commit.
Repeat deletes still retract leaked memories without duplicating tombstones.

**Offload and backup.** `offload.drain` uploads oldest-first (≤1 GiB/night),
persists the YouTube video id immediately after insert (retries verify instead
of re-uploading), polls to processed, verifies explicit `private` + duration,
then calls `mark_offloaded`. Pruning triggers only at ≥180 GiB journal video or
≥70% filesystem use; it deletes only verified entries older than the newest 12
months and stops near 65%. `backup.drain` builds a per-entry bundle (audio,
transcript, summary, manifest, DB row, YouTube id; video excluded),
Fernet-encrypts it, uploads to `journal-backup/<entry_id>/<sha256>.enc`, reads
back and verifies, then calls `mark_backup_verified`—the sole signal allowing
device copies to clear. Nightly tombstone drains delete/verify YouTube videos
and purge/verify backup prefixes before marking done.

**Reminders.** Three independent paths: Telegram daily notify job
(`potaeto://journal/record` plus laptop URL when `POTAETO_JOURNAL_PUBLIC_URL` is
set); `GET /reminder.ics?token=` daily event with `RRULE` + `VALARM` in the
stored timezone, verified against stored SHA-256 token hash; and the Android
on-device alarm. `PUT /settings` validates `HH:MM` and IANA timezone and
enables reminder/missed-day jobs. Missed-day sends at most one nudge per user
per missed local day.

## API contract summary

- Prefix `/v1/journal`. Statuses: 400 validation/missing seqs, 401 bad ICS/media
  ticket, 404 missing/foreign/deleted, 409 conflicting id/seq, 422 hash mismatch,
  503 disabled ticket signer or no LLM provider, 507 disk reserve.
- All routes use `require_device` except `GET /reminder.ics` (hashed token,
  constant-time compare) and `GET .../media/{seq}` + `GET .../thumbnail` (signed
  `?t=` entry ticket kind `journal` bound to entry/user/device; wrong kind/entry/
  expiry → 401; no signer → 503; or device auth).
- `GET /sessions/{entry_id}` adds per-segment durations (30 s sealed segments;
  last = `duration_sec - 30*(n-1)` clamped ≥0) and `crisis_resources` if flagged.

## Configuration, flags, dependencies

- **Flags/kill switches:** `scheduler_enabled` gates job seeding; reminder and
  missed-day jobs seed disabled and enable only on settings save; pipeline job
  seeds enabled every 15 minutes. Live helper is client-side opt-in (default
  off). Media tickets fail closed without `POTAETO_MEDIA_TICKET_SECRET`.
  Offload/backup CLIs print setup guidance and exit 0 when unconfigured (queues
  hold). There is no global journal enable flag.
- **Environment:** `POTAETO_JOURNAL_DIR_NAME` (default `journal`),
  `POTAETO_JOURNAL_PUBLIC_URL`, `POTAETO_JOURNAL_PROVIDER` (`opencode_go`),
  `POTAETO_JOURNAL_MODEL` (`muse-ember-1.1`), `POTAETO_JOURNAL_YT_CLIENT_ID`/
  `_CLIENT_SECRET`/`_REFRESH_TOKEN`, `POTAETO_JOURNAL_BACKUP_BUCKET`/
  `_ENDPOINT_URL`/`_REGION`/`_ACCESS_KEY_ID`/`_SECRET_ACCESS_KEY`/`_KEY_FILE`,
  `POTAETO_MEDIA_TICKET_SECRET` (shared library signer), optional
  `POTAETO_FFMPEG_PATH`/`POTAETO_FFPROBE_PATH`.
- **Dependencies/sidecars:** backend `library` (ticket signer,
  `local_media_response`, `MediaTicketError`) + `memory` (`MemoryTools`); frontend
  `movement` (dynamic import for Android system settings) + `voice` (WAV/STT
  client); external ffmpeg/ffprobe, voice-worker Whisper
  `transcribe_with_timestamps`, Telegram bot, YouTube Data API v3, S3-compatible
  storage (`boto3`), and systemd user timers.
- **Caveat:** `JournalRepo.delete_entry` also retracts memories via direct SQL
  mirroring `MemoryService.retract` (see PATTERNS).
