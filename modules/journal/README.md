# Self Journal

Repository docs: [Architecture](../../docs/ARCHITECTURE.md) · [Patterns](../../docs/PATTERNS.md) · [Module guide](../../docs/MODULE_GUIDE.md) · [Module catalog](../../docs/MODULES.md).

Private daily video/audio journal: device-first vault sync, transcription,
summaries into long-term memory, optional live question bubbles, reminders,
encrypted offsite backup, and private YouTube offload.

## Owned surfaces

| Surface | Paths |
|---|---|
| Backend | `apps/orchestrator/app/modules/journal/` (router `/v1/journal`) |
| Backend tests | `apps/orchestrator/tests/test_journal_*.py` |
| Frontend | `src/modules/journal/`, `src/app/journal/` (routes `/journal`, `/journal/record`, `/journal/view?entry=<id>`) |
| Native | `src-tauri/plugins/tauri-plugin-journal/` (Android Kotlin vault; desktop stub) |
| Deploy | `deploy/potaeto-journal-offload.{service,timer}`, `deploy/potaeto-journal-backup.{service,timer}` |
| Docs | `modules/journal/` |

## Public APIs and types

### Backend (`app.modules.journal`)

`__init__.py` exports: `JournalSettings`, `JournalPaths`,
`resolve_journal_paths`, `JournalRepo`, `JournalTools`,
`resolve_journal_provider`, `run_pending`, `run_pending_async`,
`seed_journal_reminder_job`, `seed_journal_missed_day_job`,
`seed_journal_pipeline_job`, and `run_journal_missed_day_check`.

`module.py` mounts `api.router` and contributes the job-only tool
`journal_missed_day` only when `ModuleToolContext.include_journal_jobs` is true
(scheduler job runner; never interactive chat/Telegram). `runtime.startup`
seeds scheduler jobs only when `scheduler_enabled` is set:

- `journal.reminder.v1` — daily Telegram `notify`, seeded disabled; enabled by
  `PUT /v1/journal/settings`.
- `journal.missed_day.v1` — next-morning nudge (`journal_missed_day`), seeded
  disabled; enabled by the same settings save.
- `journal.pipeline.v1` — enabled transcript/summary drain every 15 minutes.

### HTTP endpoints (`/v1/journal`)

All routes require device auth and scope by `user_id` (foreign ids are 404),
except `GET /reminder.ics` (capability token) and media routes (signed entry
ticket or device auth):

- `POST /sessions`, `GET /sessions`, `GET /sessions/{entry_id}`
- `HEAD|PUT /sessions/{entry_id}/segments/{seq}` (`PUT` supports `Content-Range`
  resume), `POST /sessions/{entry_id}/complete`
- `POST /sessions/{entry_id}/media/ticket`,
  `POST /sessions/{entry_id}/media/{seq}/ticket`,
  `GET /sessions/{entry_id}/media/{seq}`, `GET /sessions/{entry_id}/thumbnail`
- `POST /sessions/{entry_id}/live-bubbles`, `POST /live-bubble`,
  `DELETE /sessions/{entry_id}`, `GET /search`, `GET /on-this-day`
- `GET|PUT /settings`, `POST /settings/reminder-token/rotate`, `GET /reminder.ics`

### Frontend and native

`lib/api.ts` exports `JournalApi` (typed endpoint wrappers and normalizers);
`lib/types.ts` holds shared types. `JournalVault` is implemented by
`OpfsJournalVault` (`lib/vault.ts`, laptop OPFS, 15 GiB cap) and
`NativeJournalVault` (`lib/vault-native.ts`, Android, 1 GiB native cap),
selected by `selectJournalVault()` in `lib/vault-facade.ts`. Other helpers:
`SegmentRecorder` (`lib/capture.ts`), `JournalUploader` (`lib/uploader.ts`),
`LiveBubbleGate`/`attachLiveTap` (`lib/liveBubble.ts`, `lib/liveTap.ts`),
pending delete/bubble queues, `lib/reminders.ts`, `lib/export.ts`,
`lib/prompts.ts`.

Components: `RecordScreen`, `JournalList`, `EntryDetail`, `JournalSettings`,
`BubbleOverlay`, `StateBadges`, and overlay `JournalDeepLinkNav` (declared in
`module.toml` for the `potaeto://journal/record` deep link).

The Android plugin (`tauri-plugin-journal`) owns `seal_segment`, session and
segment reads, `mark_acked`, `clear_backed_up`, `delete_session`, `recover`,
`export_session`, `schedule_reminder`, and `cancel_reminder`. Its frontend
bridge is `native/journal.ts`; see the plugin README for the command table.

## Key concepts

- **Device is the vault.** Capture writes standalone ~30 s segments locally
  (`seg-NNN.seg`) and never waits on the server. Clients probe with `HEAD`,
  upload with `X-Sha256`, and only record `server_verified` after every segment
  ACK. Device copies clear only when `backup_verified_at` is set.
- **Honest states.** Entry state is `receiving` → `server_verified` (soft
  `deleted`); `offloaded_at`/`backup_verified_at` are separate facts, and
  transcript/summary status dots are independent.
- **Pipeline.** The scheduler drain extracts 16 kHz mono Opus audio, transcribes
  with word timestamps via the voice worker, stores FTS-indexed text, and
  summarises through the dedicated journal provider/model into journal memory
  (`source_ref=journal:<entry_id>`), with leak-safe crisis rules.
- **Live helper (default off).** Optional WebAudio tap sends 8–12 s WAV chunks
  to the user's voice worker; client gating (first after 75 s, ≥60 s apart, ≤5
  per session) calls `POST /live-bubble`; no PCM leaves the device when off.
- **Deletion and offsite.** Delete scrubs DB/FTS/files, retracts derived
  memories, and enqueues `youtube` and `backup` tombstones. Nightly systemd
  timers upload to YouTube with explicit `privacyStatus=private`, verify, then
  build/encrypt/read-back-verify per-entry S3-compatible backups.

## Commands

```bash
python3 scripts/modules.py test journal
cd apps/orchestrator && .venv/bin/pytest tests/test_journal_api.py -q
cd apps/orchestrator && .venv/bin/pytest tests/test_journal_*.py -q
npx vitest run src/modules/journal src/app/journal
cd src-tauri && cargo check
cd apps/orchestrator && .venv/bin/python -m app.modules.journal.offload_smoke
```

Nightly entrypoints (from `apps/orchestrator`): `python -m
app.modules.journal.offload` and `python -m app.modules.journal.backup`. Also
run `python3 scripts/modules.py check`, `python3 scripts/check_boundaries.py`,
and `bash scripts/check-pii.sh` before finishing.

## Docs index

- [DESIGN.md](DESIGN.md) — architecture, schema, flows, API contract, invariants
- [PATTERNS.md](PATTERNS.md) — implementation patterns, security rules, pitfalls
- [AGENTS.md](AGENTS.md) — working guide for agents
- [docs/self-journal-design.md](docs/self-journal-design.md) — approved product/design spec
- [docs/self-journal-plan.md](docs/self-journal-plan.md) — implementation plan/history
- [docs/setup.md](docs/setup.md) — operator checklist for YouTube/backup accounts and keys
- [docs/rollout.md](docs/rollout.md) — deployment checklist (historical; verify paths)
