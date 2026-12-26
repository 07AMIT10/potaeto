# Self Journal rollout checklist (operator)

Operator rollout for the Self Journal feature, following the patterns in
`deploy/README.md`. This document was produced by Task 12 steps 1–2 only
(verification + this checklist). **No deployment was performed**: no ssh,
rsync, service restart, or real-database migration happened while writing
it. Steps below are for the operator to execute later. Placeholders only —
no real hosts, addresses, accounts, or secrets belong in this repository
(see `modules/journal/docs/setup.md` for the secret-bearing placeholders).

Design reference: `modules/journal/docs/self-journal-design.md`.
User-executed account setup: `modules/journal/docs/setup.md`.

## 0. Preconditions (all must hold before touching the host)

- [ ] The production web build succeeds. It does **not** today (see the
      evidence section: a pre-existing Next page-type error in
      `src/app/patterns/page.tsx`, present at the base commit, plus a
      Turbopack/symlink resolution failure in the nested verification
      worktree). Fix/build on a normal checkout first; do not deploy a
      web export produced by the failed build. `blocked-by-preexisting-build`
- [ ] The user checklist in `modules/journal/docs/setup.md` is complete (dedicated
      Google account, published OAuth consent screen, free-tier backup
      bucket, backup key recorded in the user's password manager). Until
      then the nightly offload/backup jobs hold their queues against
      mocks/fakes and real-environment acceptance (§14.8–9) stays owed.
      `owed-user-checklist`
- [ ] Host probes recorded (owed-core-host, not done in Task 12):
  - [ ] `ffmpeg` reachable via the service binary discovery
        (`shutil.which`, then the service `bin/` dir) and extraction
        verified on a real journal segment (audio + thumbnail).
  - [ ] Deployed `whisper-cli` flag verified on the host (`-oj`/`-ojf`
        JSON output with word/token timestamps) — the flag in code is
        from whisper.cpp documentation, not yet verified against the
        deployed binary.
  - [ ] Whisper model measured on the host (`ggml-base.en` vs
        `small.en` on journal-style speech); record choice + timing.
        The shipped default is `ggml-base.en` until measured.

## 1. Pre-deploy backup — verified restorable before any change

Follow `deploy/README.md` §7 (online backup API, never a raw copy of a
live WAL database):

```bash
sudo -u <service-user> env \
  POTAETO_DB_PATH=/opt/potaeto/data/potaeto.db \
  POTAETO_BACKUP_DIR=/opt/potaeto/backups \
  POTAETO_MEMORY_DIR=<agent-memory-dir> \
  /opt/potaeto/scripts/backup.sh
```

- [ ] Snapshot written and gzip + `PRAGMA integrity_check` verified by
      the script.
- [ ] Restore rehearsal to a scratch database succeeds
      (`scripts/restore.sh --dry-run`, or gunzip the `potaeto-*.db.gz`
      snapshot and run `PRAGMA integrity_check` → `ok`). Anchor globs
      on `potaeto-` so telemetry/host sidecars are never mistaken for
      the app database.
- [ ] Keep this pre-deploy snapshot until the smoke checks in §5 pass.

## 2. Deploy code and web export

Build the static export with an empty core URL (per `deploy/README.md`
§2; a set `NEXT_PUBLIC_CORE_URL` fails/behaves wrongly in production):

```bash
NEXT_PUBLIC_CORE_URL= npm run build   # produces ./out
```

Sync to the deployment directory with the same exclusions as
`deploy/README.md` §2 (`.git`, `.next`, `node_modules`, `.venv`, `.env*`,
`data`, `backups`, caches, local-only trees; never `--delete-excluded`),
then recreate writable state (`data/`, `backups/`) if needed:

```bash
sudo rsync -a --delete \
  --exclude .git --exclude .next --exclude node_modules --exclude .venv \
  --exclude .env --exclude .env.local \
  --exclude data --exclude backups --exclude exports \
  --exclude .superpowers --exclude legacy --exclude supabase \
  --exclude __pycache__ --exclude .pytest_cache \
  --exclude .mypy_cache --exclude .ruff_cache \
  ./ /opt/potaeto/
sudo install -d -o <service-user> -g <service-user> /opt/potaeto/data /opt/potaeto/backups
```

- [ ] Install/refresh the orchestrator dependencies in the existing
      on-host venv (`.venv` is excluded from syncs and survives):
      `sudo /opt/potaeto/apps/orchestrator/.venv/bin/pip install -e /opt/potaeto/apps/orchestrator`
      (this pulls the journal dependencies added to `pyproject.toml`:
      `boto3`, `cryptography`, `google-api-python-client`).
- [ ] Add journal env placeholders to the existing `0600` env file
      (values from `modules/journal/docs/setup.md` §4; replace locally, never
      commit): `POTAETO_JOURNAL_YT_CLIENT_ID`,
      `POTAETO_JOURNAL_YT_CLIENT_SECRET`, `POTAETO_JOURNAL_YT_REFRESH_TOKEN`,
      `POTAETO_JOURNAL_BACKUP_BUCKET`, `POTAETO_JOURNAL_BACKUP_ENDPOINT_URL`,
      `POTAETO_JOURNAL_BACKUP_REGION`, `POTAETO_JOURNAL_BACKUP_ACCESS_KEY_ID`,
      `POTAETO_JOURNAL_BACKUP_SECRET_ACCESS_KEY`,
      `POTAETO_JOURNAL_BACKUP_KEY_FILE`, plus
      `POTAETO_JOURNAL_PUBLIC_URL=<https-origin-placeholder>` (the laptop
      HTTPS origin used in reminder links). Confirm `chmod 600`.

## 3. Migration 0031 on the real database + restart

Migration `0031_journal.sql` is additive (`CREATE TABLE IF NOT EXISTS`
for new journal tables only) and is applied by the core at startup
(`run_migrations` in `app/main.py` / `app/db/connection.py`).

- [ ] Stop the core (one writer per database), deploy per §2, then start
      it and confirm migration 0031 applied cleanly in the core log.
- [ ] Verify journal tables exist and the database is healthy:
      `sqlite3 /opt/potaeto/data/potaeto.db '.tables'` (journal tables
      present) and `PRAGMA integrity_check`.
- [ ] Restart the voice unit as well (journal transcription uses the
      voice worker path), then health-check both loopback services
      (core and voice) per `deploy/README.md` §4.

## 4. Scheduler seeding behaviour + nightly user timers

Seed behaviour is automatic at core boot, gated on
`POTAETO_SCHEDULER_ENABLED=1` (no seeding and no job runner when off):

- **Pipeline job** (`journal.pipeline.v1`, `*/15 * * * *`): seeded
  **enabled** if missing; re-seeding never modifies an existing job.
  This drains transcribe/summary (`journal_pipeline` workflow step,
  oldest-first, idempotent per entry).
- **Daily reminder job** (`journal.reminder.v1`): seeded **disabled**
  (default 21:30 in the configured timezone); it is enabled only when
  the user saves reminder settings (`PUT /v1/journal/settings`), which
  also syncs schedule/timezone and the workflow links (phone deep link
  `potaeto://journal/record`, laptop `<public-url>/journal/record`).
- **Missed-day job** (`journal.missed_day.v1`): seeded **disabled**;
  enabled together with the reminder on settings save.

Checks and timers (systemd **user** units, as in `modules/journal/docs/setup.md` §6):

```bash
mkdir -p ~/.config/systemd/user
cp /opt/potaeto/deploy/potaeto-journal-offload.* ~/.config/systemd/user/
cp /opt/potaeto/deploy/potaeto-journal-backup.* ~/.config/systemd/user/
sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now potaeto-journal-offload.timer potaeto-journal-backup.timer
systemctl --user list-timers 'potaeto-journal-*'
```

- [ ] Core log shows the pipeline job seeded (enabled) and the
      reminder/missed-day jobs seeded (disabled) on first boot, or
      already-present jobs left untouched on later boots.
- [ ] Offload timer ~02:00 and backup timer ~03:00 (nightly order:
      offload drain → YouTube tombstones → backup tombstones/drain →
      pruning), `Persistent=true` with randomized delay.

## 5. Smoke entry — phone and laptop

- [ ] Pair devices if needed (`python -m app.cli pair`, per
      `deploy/README.md` §6) and install the Android build produced
      from a successful `out/` export (no APK was built or sideloaded
      during Task 12; see evidence).
- [ ] Phone (Android app): record a ~2-minute test entry. Confirm it
      reaches **Server-verified** in `/journal` (segments ACKed only
      after hash-verify + DB commit), then transcript `done`, summary
      present, FTS search finds a spoken word, and a `kind=journal`
      memory node exists for the entry.
- [ ] Laptop (browser PWA over the HTTPS tunnel origin, also at home):
      record a second ~2-minute test entry and confirm the same states.
      A plain-HTTP origin must show the honest secure-context error
      instead of a record button.
- [ ] Delete tombstone check: delete one smoke entry and confirm local
      files/FTS rows are purged, `youtube` + `backup` tombstones are
      enqueued, the "deletion pending backup purge" state shows, the
      device copy is not re-uploaded on next sync, and (mocked until
      `modules/journal/docs/setup.md` is done; real thereafter) the tombstones
      drain to verified completion: YouTube delete verified gone,
      backup prefix purged. Run the drains on demand with
      `systemctl --user start potaeto-journal-offload.service potaeto-journal-backup.service`.

## 6. Rollback notes

- [ ] **Heads-up first:** if anything in §3–§5 fails, stop the core,
      disable the journal timers
      (`systemctl --user disable --now potaeto-journal-offload.timer potaeto-journal-backup.timer`),
      and restore the pre-deploy backup from §1
      (`scripts/restore.sh --dry-run` first, then for real, per
      `deploy/README.md` §7), rsync the previous release back, and
      restart core/voice. Verify `/v1/health` on loopback.
- [ ] Migration 0031 is additive-only; a code-only rollback may leave
      the journal tables in place harmlessly, but the §1 restore is the
      authoritative rollback (it also reverts seeded scheduler jobs).
      Do not hand-drop tables.
- [ ] Device copies are never cleared by rollback: unsynced segments
      stay in the phone/laptop vaults and re-sync against a restored
      server by hash-addressed dedupe.
- [ ] Journal env placeholders are inert with timers disabled;
      remove/rotate them only when rotating the dedicated account
      credentials (`modules/journal/docs/setup.md` §8).

## Evidence — Task 12 steps 1–2 verification (2026-12-13, HEAD `94c6411`)

Verification only; no deployment, ssh, rsync, restart, real-DB
migration, sideload, or code edits were performed. Base for diffs:
`a587d2e`. Excluded backend collection files are pre-existing:
`git diff a587d2e..HEAD --name-only | grep -E "kokoro|supertonic"` is
empty, and `--collect-only` on them fails only with
`ModuleNotFoundError: No module named 'numpy'` (both files).

- **Backend full (pytest):** `cd apps/orchestrator && PYTHONPATH=$PWD .venv/bin/python -m pytest -q --ignore=tests/test_kokoro_tts.py --ignore=tests/test_supertonic_tts.py`
  → `2062 passed, 5 skipped, 12 warnings in 156.46s`.
- **Backend ruff (journal-touched `.py` files from the diff):**
  `ruff check` on all `apps/orchestrator/**/*.py` files in
  `git diff a587d2e..HEAD --name-only` → **FAIL, 19 errors** (exit 1):
  `app/journal/backup.py:475 I001`, `app/journal/offload.py:667 I001`,
  `app/journal/reminders.py:18 I001`, `app/journal/reminders.py:420 F841`
  (unused `ids`), `app/main.py:3 I001`,
  `app/workflows/steps.py:133/209 BLE001`, `app/workflows/steps.py:600/611 RUF015`
  (the four `steps.py` findings are documented pre-existing in earlier
  task reports), and `I001` in ten journal test files
  (`test_journal_api/backup/offload/on_this_day/pipeline/reminders×2/repo/stt/summary`).
  No code was fixed in this task; reported as-is.
- **Web full (vitest):** `npx vitest run` →
  `Test Files 142 passed (142)`, `Tests 1393 passed (1393)`, 43.04s.
- **Types:** `npx tsc --noEmit` → clean, exit 0, no output.
- **Web eslint (journal-touched `.ts/.tsx` files only):** **FAIL,
  1 error + 7 warnings** (exit 1) — all eight findings are on
  pre-existing lines untouched by the journal hunks:
  `src/app/(app)/chat/[entityId]/ChatUI.tsx` lines 181, 311, 386, 407,
  533, 841 (`react-hooks/*` warnings) and 991 (`react-hooks/preserve-manual-memoization`
  error; the journal hunk in this file only adds a `/journal` link near
  line 1250), plus `src/app/page.tsx:15` (warning; journal hunk is a
  link/grid change near lines 92–99). No journal-new file findings.
- **Build attempt:** `npm run build` → **FAIL before page-type
  checking**: Next.js 16.4.6 (Turbopack) `Build error occurred …
  Could not find the Next.js package (next/package.json)`, resolved
  from the worktree `src/app`, with the workspace root at the nested
  worktree — the known symlink/Turbopack issue with `node_modules`
  symlinked from the main checkout in this nested worktree. It did not
  reach the known pre-existing patterns error, which was re-verified
  separately: `git show a587d2e:src/app/patterns/page.tsx | grep -n "PatternsPageContent\|export"`
  → line 99 `export function PatternsPageContent()`, line 803
  `export default function PatternsPage()`. The build therefore neither
  passed nor failed on journal code in this worktree; a successful
  production build remains owed (see §0). No `out/` was produced.
- **PII scan:** `bash scripts/check-pii.sh` on the full working tree →
  `clean` (1251 files at run time), exit 0.
- **APK compile:** skipped — `out/` did not exist before the build
  attempt and the build produced none, so the APK route was not run.
  Nothing was sideloaded (no device).

## §14 criterion mapping

Labels: `covered-by-test` (named test), `covered-by-manual-device`
(owed), `owed-core-host`, `owed-user-checklist`,
`blocked-by-preexisting-build`. "Covered-by-test" claims only what the
named tests assert; device/host/user steps are never claimed done.

| §14 | Criterion (short) | Classification |
|---|---|---|
| 1 | Kill Android app mid-recording; recover to last sealed segment, ≤30 s loss | `covered-by-test` (Kotlin `JournalStoreTest.recoverAdoptsSealerWrittenFileAfterCrashBeforeManifestRow`, `recoverMarksTruncatedTailPartialWithActualHashAndBytes`, `recoverDropsSameSizeHashMismatch`; web `vault.test.ts` orphan/crash adoption) — Kotlin tests exist in-tree but were not re-run in Task 12 + `covered-by-manual-device` owed (real kill/reopen on phone) |
| 2 | Host off a full day: phone records, on-device reminder fires, syncs on return with zero manual steps | `covered-by-test` partial (`uploader.test.ts` HEAD-skip/backoff/circuit/complete-last; `reminders.test.ts` native scheduling; `RecordScreen.test.tsx` record-while-unavailable flow) + `covered-by-manual-device` owed + `owed-core-host` owed (real host-off day) |
| 3 | Corrupt one uploaded byte: server rejects on hash, device copy retained, retry ACKs duplicate-safe | `covered-by-test` (`test_journal_api.py::test_corrupt_segment_is_422_and_entry_stays_receiving`, `test_segment_reupload_is_duplicate_ack`; `test_journal_repo.py::test_record_segment_duplicate_sha_is_ack_without_second_row`; uploader does not mark synced on failed PUT) |
| 4 | Whisper stopped: Server-verified + Transcript pending; restart drains oldest-first | `covered-by-test` partial (`test_journal_pipeline.py::test_process_entry_stt_failure_stays_pending_with_error`, `test_run_pending_drains_oldest_first_with_limit`, `test_run_pending_continues_after_failure`) + `owed-core-host` owed (real whisper stop/restart, flag + model probes) |
| 5 | Disk guard <500 MB free: `507`, nothing ACKs, device badges show held days/size | `covered-by-test` (`test_journal_api.py::test_put_beyond_disk_reserve_is_507_before_writing`; `api.test.ts` 507→`CoreError`; `JournalList.test.tsx` only-on-device banner thresholds) + `covered-by-manual-device` owed (real-device badge under a forced low-disk host) |
| 6 | Live helper OFF = zero live traffic, recording/transcription unaffected; ON = ≤15 words, ≥60 s apart, max 5, stale dropped, engaged Q&A in summary | `covered-by-test` for OFF-zero-traffic (`RecordScreen.test.tsx` "live helper OFF (factory default): zero live fetches during recording"), cadence/max-5/stale (`liveBubble.test.ts`), validation/dedupe (`test_journal_live.py` overlong/category/muted/dedupe), engaged/pinned persistence (`test_journal_api.py::test_live_bubbles_round_trip_and_foreign_404`, RecordScreen "engaged/pinned only"). No dedicated test was located asserting engaged Q&A appears inside the summary text — that sub-claim is **not** covered-by-test |
| 7 | Vault caps: phone 1 GB stops cleanly without losing a sealed segment; laptop OPFS quota warning | `covered-by-test` (`vault.test.ts` `VaultFullError` at cap, never evicts; `vault-native.test.ts` 1 GiB phone cap + vault-full propagation; Kotlin `JournalStoreTest.capRefusalLeavesExistingSegmentsUntouched`, not re-run in Task 12) + `covered-by-manual-device` owed (fill a real phone vault) |
| 8 | Backup-verified only after offsite read-back; device copy clears only afterwards | `covered-by-test` mocked (`test_device_copy_cleared_only_after_backup_verified` in `uploader.test.ts`; `test_journal_backup.py::test_drain_marks_verified_only_after_readback`, `test_drain_tampered_bundle_does_not_mark`; Kotlin `clearBackedUpRefusesUnackedSegment`) + `owed-user-checklist` + `owed-core-host` owed (real bucket read-back) |
| 9 | YouTube offload: private by explicit flag, processed verified, DB id+hash before local deletion eligible; deletion only under §8.2 triggers | `covered-by-test` mocked (`test_journal_offload.py::test_drain_uploads_oldest_first_and_marks_after_verify`, verify-failure/duration-mismatch stay queued, `test_should_prune_truth_table`, `test_select_prune_candidates_excludes_newest_12_months`, `test_google_client_sets_private_explicitly_and_parses_duration`) + `owed-user-checklist` owed (real test-channel upload/verify/delete via `app.journal.offload_smoke`) |
| 10 | Laptop recording from tunnel HTTPS origin at home; honest error over plain HTTP | `covered-by-test` error path (`RecordScreen.test.tsx` secure-context error instead of record button) + `covered-by-manual-device` owed (real laptop HTTPS recording) + `owed-core-host` owed (tunnel origin) + `blocked-by-preexisting-build` for deploying the web export from this worktree (see Evidence) |
| 11 | Existing suites pass (web vitest, orchestrator pytest) + new journal tests at the seams | `covered-by-test` — this run: backend `2062 passed, 5 skipped` (2 numpy-collection files excluded, pre-existing and untouched by the branch), web `1393 passed`, `tsc --noEmit` clean. Ruff and eslint are **not** green (see Evidence); §14.11 as worded covers the test suites |
| 12 | Summary consent split: helper OFF still summarises via configured provider, state visible when queued; settings copy distinguishes toggles; no non-configured provider | `covered-by-test` (`test_journal_summary.py` provider-raises→pending→retry, `test_process_entry_without_provider_leaves_summary_pending`, `test_process_entry_with_provider_runs_summary_same_call`, `test_complete_text_*` dispatch; `journal-pages.test.tsx` settings distinguish live listening from nightly summary) + `owed-core-host` owed (real configured-provider summary on the host) |
| 13 | Crisis fixture: flagged, no crisis quote/content in summary/memory, resources block on detail | `covered-by-test` (`test_journal_summary.py::test_summarize_crisis_flagged_and_stripped_from_memory` and sibling crisis tests; `EntryDetail.test.tsx` / `journal-pages.test.tsx` resources block shown for crisis, absent for normal) |
| 14 | Delete propagation: purge local/device, YouTube tombstone mock-verified, "deletion pending backup purge" shown, offsite gone ≤1 cycle | `covered-by-test` mocked (`test_journal_api.py::test_delete_purges_files_and_tombstones_repeat_is_200`; `test_journal_repo.py::test_delete_entry_leaves_tombstone_per_kind_and_purges`; `pendingDeletes.test.ts`; `test_journal_offload.py` YouTube tombstone done-only-after-verified-gone; `test_journal_backup.py` purge/tombstone tests; delete-confirm copy mentions the backup/YouTube window). The ≤7-day bound itself is the nightly-timer operational bound, not a timed test + `owed-user-checklist` owed (real YouTube/backup purge) |
| 15 | Telegram phone tap opens Android app record screen; laptop tap opens PWA; real Phase-7 acceptance gated on user checklist after mocked acceptance | `covered-by-test` mocked (`test_journal_reminders.py::test_android_manifest_declares_record_deep_link_and_exact_alarm`, `test_main_activity_translates_intent_to_record_hash`, `test_workflow_notify_step_contains_both_links`; `JournalDeepLinkNav.test.tsx` hash→record route) + `covered-by-manual-device` owed (real Telegram tap on phone and laptop) + `owed-user-checklist` owed (real upload/backup acceptance) |

## Owed verifications (not done in Task 12 steps 1–2)

- **Manual device:** §14.1 real kill-mid-recording recovery on the
  phone; §14.2 host-off day with on-device reminder; §14.5 real-device
  held-size badges; §14.7 filling a real 1 GB phone vault; §14.10
  laptop recording from the tunnel HTTPS origin at home; §14.15 real
  Telegram taps (phone app deep link, laptop PWA). Kotlin store tests
  exist in-tree but were not executed in this verification pass.
- **Core host:** whisper flag verification against the deployed
  binary, whisper model (`ggml-base.en` vs `small.en`) timing/accuracy
  measurement, real `ffmpeg` extraction probe, whisper stop/restart
  drain (§14.4), real configured-provider summary (§14.12), disk-guard
  on the real host (§14.5), and the §5 smoke entries (phone + laptop)
  with transcript/summary/FTS/memory confirmation.
- **User checklist (`modules/journal/docs/setup.md`):** dedicated Google
  account, published OAuth consent screen, refresh token + backup
  bucket keys into the `0600` env file, backup key into the user's
  password manager, `app.journal.offload_smoke` real-account pass —
  gating real §14.8/§14.9/§14.14/§14.15 acceptance.
- **Build:** a successful production `npm run build` (fix or work
  around the pre-existing `PatternsPageContent` page-export error at
  the base commit, and build outside the symlinked nested worktree),
  then the APK build from the resulting `out/` — none of which was
  performed here.
- **Lint debt recorded, not fixed here:** ruff 19 findings and eslint
  1 error/7 warnings detailed in the Evidence section.
