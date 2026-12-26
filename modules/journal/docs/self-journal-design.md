# Self Journal — Design

**Date:** 2026-12-13
**Branch:** `feat/self-journal` (from `origin/main`, worktree `.worktrees/self-journal`)
**Status:** Approved shape with user decisions recorded in §10. Pending builder check.

## 1. Intent and the why

Once a day, usually in the evening, the user opens Potaeto on their phone
(Android app) or laptop (browser PWA), front camera opens immediately, and
they talk for 5–15 minutes about what happened that day and what they are
thinking about. Potaeto transcribes it, summarises it, and folds it into
durable long-term memory, so that weeks later the user (or Potaeto) can
answer "what did I say about X last month?", resurface "on this day"
moments, and notice slow trends in mood/energy and recurring open loops.

The journal is intimate and must feel effortless: under 30 seconds from
reminder tap to talking, nothing to fill in beforehand, and no entry is
ever lost because a server was down, a battery saver killed the app, or a
disk misbehaved. A journal that loses days will not be trusted, and an
untrusted journal will not be used.

## 2. Core product decision: video captured, transcript is the product

- **Capture front-camera video**, bitrate-capped (720p ideal, ~1.0–1.2 Mbps
  total, ~90–150 MB per 10-minute entry). Recording to a lens changes how
  the user speaks; faces, tears, and energy are information audio alone
  cannot recreate later.
- **The transcript is the retrieval product.** Search, summaries, memory
  writes, trends, and "ask Potaeto about my journal" all operate on text.
  Video is retained for replay-at-timestamp and as a memory cue, not as
  the primary artefact.
- **Camera-covered / audio-only escape hatch:** a one-tap toggle during
  recording for late-night or self-conscious days. Video track is then
  not recorded; everything else is identical.
- No face/emotion recognition, no share/export-to-social in v1.

## 3. Goals, non-goals, anti-goals

### Goals

1. Daily video journal from Android app and laptop browser, one code path.
2. Never lose an entry to server downtime, app kill, reboot, network loss,
   or power loss beyond at most one open 30-second segment.
3. Retention always, at zero out-of-pocket running cost: media lives on
   the self-hosted "core-host" server; a private YouTube channel is the cold
   offsite copy for video; audio, transcripts, and manifests additionally
   get a free-tier offsite backup (§8).
4. Transcription and a nightly summary land in durable memory
   (`MemoryService`, kind `journal`) so the journal compounds with the
   rest of Potaeto.
5. Full-text search over transcripts/summaries; on-this-day resurfacing.
6. Optional live helper ("stream chat" question bubbles) with a hard,
   verifiable off switch (§7).
7. Reminders by Telegram, calendar event, and on-device alarm — at least
   the on-device and calendar paths work with the server down.

### Non-goals (v1)

- Native CameraX recording (browser/WebView capture first; native only if
  the WebView path proves flaky on the real phone).
- Live/streaming transcription display; on-device transcription.
- Client-side end-to-end encryption (kills server-side search/transcription;
  revisit only if the threat model changes).
- Video editing, highlight reels, sharing, public posting.
- Multi-user support of any kind. Single-user system; device bearer auth
  as elsewhere in Potaeto.

### Anti-goals (things that would make this a failure even if it "works")

- Losing a day silently, or ever claiming "backed up" for merely "received."
- Recording being gated on server health, network, or transcription.
- Guilt-trippy streak mechanics. Use a compassionate "5 of the last 7
  days" framing with automatic freeze on a missed day.
- Sending video, frames, or face data to any LLM provider, ever.
- Sending journal text to any provider other than the one already
  configured for Potaeto, or blurring the line between live listening
  (default off) and nightly summary processing (§8.1) in settings copy.
- Deleting an entry locally while copies linger on YouTube or in the
  offsite backup (§5 step 4, §8.3).
- Any running cost charged to the user (no paid storage tiers in v1).
- Potaeto speaking aloud during recording (no TTS in the live helper).

## 4. Constraints and facts this design builds on

- Stack: Next.js static PWA (`out/`), Tauri v2 Android app wrapping the
  same export, FastAPI core on loopback :8010 behind Caddy, voice worker
  on :8012, SQLite WAL. The core host is reachable over the
  user's private network and via an HTTPS tunnel domain.
- Core-host audit: size free disk headroom against the journal retention
  budget before rollout; keep concrete capacity figures in private operator
  notes, never in Git. ffmpeg 7.x should be available in the service `bin/`
  directory (not required on system PATH). Systemd *user* timers are the
  established scheduling pattern on the host.
- Android manifest already declares CAMERA, RECORD_AUDIO,
  POST_NOTIFICATIONS; the Tauri WebView host already grants
  `RESOURCE_VIDEO_CAPTURE` / `RESOURCE_AUDIO_CAPTURE` via
  `RustWebChromeClient`.
- Existing reusable machinery (see §12 for paths):
  - Movement plugin's native WAL store + ack-watermark uploader +
    boot-rearm receiver — the local-first precedent.
  - Library `stage_upload` — streaming-to-`.part`, SHA-256, atomic rename.
  - Voice worker batch Whisper endpoint `/v1/voice/transcribe`.
  - `MemoryTools.memory_journal()` / `MemoryService.add(kind="journal")`.
  - `src/lib/storage/persistence.ts` — `persist()`/`estimate()` plumbing.
  - Scheduler workflow `notify` step delivers Telegram today.
  - Tauri notification plugin supports scheduled local notifications
    (present in deps, currently unused for journal purposes).
- No calendar integration exists in Potaeto today. No ntfy/push exists.
- Browser camera requires a secure context (HTTPS or localhost). The
  laptop PWA is therefore served via the tunnel HTTPS domain **also at
  home** (user decision §10) — a plain-HTTP LAN origin cannot record.

## 5. Capture experience

One responsive flow, identical on phone and laptop. Target: <30 s from
reminder tap to talking, permissions pre-granted after first run.

1. **Record screen:** live front-camera preview (`facingMode:"user"`,
   width ideal 720, frameRate ideal 24), one rotating prompt chip
   ("What happened today?" / "One thing you're avoiding" /
   "Energy 1–10 right now?" — dismissible with ×), big Record button,
   camera-cover toggle, live-helper pill (§7), elapsed timer.
2. **Recording:** pause/resume and stop; red/green recording border;
   `wakeLock` held; `visibilitychange`/interruption shows
   "Save partial / Discard / Continue". Deliberate tap-to-start only —
   no pocket recordings. Recordings under 10 s default to a Discard?
   prompt. After 60 s of silence, a gentle on-screen warning (no audio
   alarm).
3. **Done (≤30 s, non-blocking):** optional energy 1–10 slider and
   mood 1–5, one tap to save. Upload/transcription proceed in the
   background; the entry already exists on-device.
4. **Later:** `/journal` list shows thumbnail, date, one-line summary,
   and state badges (§6.4). Entry detail: playable video with
   clickable-timestamp transcript, summary, engaged live-helper Q&A
   pairs (§7), delete entry. **Deletion propagates everywhere**
   (user decision §10.8): segments, audio, transcript, FTS rows, and
   device copies are purged immediately; the YouTube copy is deleted
   via API and verified promptly through a tombstone queue; the
   offsite backup copy is purged within one backup cycle (≤7 days;
   per-entry bundle granularity or bundle rebuild — builder picks).
   Until the backup purge lands, the entry shows a "deletion pending
   backup purge" state rather than pretending it is already gone.

Codec handling: never hardcode a MIME type. Probe an ordered preference
list with `MediaRecorder.isTypeSupported()` (Safari: MP4/H.264; Chrome:
WebM/VP8–9+Opus), and store what was actually recorded. Request
`videoBitsPerSecond ≈ 1_000_000–1_200_000`, `audioBitsPerSecond = 64_000`.

## 6. Local vault and sync — the device is the vault, the core host is the first sync target

### 6.1 Segments and crash safety

- Recording is segmented into **sealed 30-second standalone files**
  (~7–8 MB each). The recorder flushes chunks at least every 5 s into
  the open segment; at 30 s the segment is finalised.
- Per segment: write `seg-NNN.part` → flush/fsync → compute SHA-256 →
  rename to `seg-NNN.seg` → append manifest row (with fsync). Power
  loss or kill at any instant leaves an orphan `.part` (discard or
  salvage), a sealed-but-unmanifested file (adopt on recovery scan), or
  a valid segment. Never in-place overwrite.
- On launch and on `BOOT_COMPLETED`: reconciliation scan verifies
  hashes against the manifest, adopts orphans, marks a truncated tail
  `recovered_partial` if its container parses else `dropped`, and the
  UI states exactly what survived. Losing more than the single open
  segment is a bug by definition.
- Segment identity is deterministic: `deviceId:sessionId:seq`.
  `captured_at` is device wall-clock at segment start (immutable);
  server stores `received_at` separately and never rewrites capture
  time. Clock skew >120 s raises a non-blocking notice.

### 6.2 Where segments live on each device

- **Android (durable):** a new native journal segment store modelled on
  `MovementStore.kt` — WAL SQLite (`segments(seq, path, sha256, bytes,
  state, acked)`, session rows with wall + monotonic timestamps),
  files in app-private storage. The WebView hands each sealed segment
  blob to the native store via the Tauri plugin bridge; the native side
  owns write/fsync/hash/manifest. Do **not** use WebView
  IndexedDB/OPFS as the phone vault (quota eviction is unaddressed in
  the current app). Boot/watchdog handling clones
  `BootAndClockReceiver` behaviour (finalise-or-resume stale sessions).
- **Laptop browser (best-effort until synced):** OPFS
  (`src/lib/storage/opfs-worker.ts` exists but is unwired — wire it),
  segments flushed every 5 s, IndexedDB as fallback. Request
  `navigator.storage.persist()` after first save; check `persisted()`
  and `estimate()` before/during writes and surface quota state. Even
  persisted OPFS/IDB can be evicted under disk pressure; the UI copy
  must say "on this laptop only" until server-verified.
- **Vault caps (user decisions §10):** phone **1 GB**, laptop **15 GB**.
  At 150 MB/day that is ~6–7 days (phone) and ~100 days (laptop).
  Warnings: ~500 MB informational; >3 unsynced days or 80% of cap →
  persistent factual banner ("N days (X MB) exist only on this
  device"). At cap: finish the current segment, seal it, and stop
  cleanly with a sync/export prompt. **Never overwrite or delete a
  segment that is not yet backup-verified** to make room.

### 6.3 Upload protocol

Per-segment, idempotent, hash-verified, ACKed segment-by-segment:

1. Probe/HEAD: server reports stored size/hash for the segment id.
2. Upload segment bytes (with `X-SHA256`; byte-range resume from the
   server-advertised offset for partials). Server writes `.part`,
   fsyncs, verifies SHA-256, atomically renames into
   `data/journal/videos/YYYY/MM/<entry>/<seq>.<ext>`, commits the DB
   row, and only then ACKs `{segment_id, sha256, stored_size,
   duplicate}`. A re-uploaded identical hash returns ACK with
   `duplicate=true`, never an error. Hash mismatch → reject, keep
   device copy, surface for retry.
3. Session manifest uploads last; "day complete" on the server requires
   manifest ACK + all segments present.
4. Retry semantics follow `Uploader.kt`: 4xx non-retryable (401/403 →
   re-pair hint), 5xx retryable — but with journal-appropriate pacing:
   exponential backoff with jitter capped at 15 min, a circuit breaker
   (3 consecutive failures → open 5 min → half-open probe), and sync
   attempts only on network-regain / app-foreground / charging, plus a
   manual "Sync now" that bypasses the breaker once. A 2xx that does
   not advance the ack watermark is a protocol error, not a loop.
5. Server disk guard: below 500 MB free on the data filesystem the
   server rejects new segment uploads with `507` and never ACKs
   unstored data.
6. Phone and laptop sessions on the same calendar day are distinct
   entries, grouped by day in the UI, never silently merged. Server
   dedupes only identical SHA-256.

Recording is **never** gated on any of this. Health checks are advisory
(cached ≤30 s, timeouts ~2 s LAN / ~5 s tunnel), run parallel to — never
before — recording. The existing `/v1/live` vs `/v1/health` split lets
the UI distinguish "box unreachable" from "server software down".

### 6.4 Entry states (the only honest vocabulary)

`Recording` → `On-device` (sealed, un-ACKed) → `Syncing…` →
`Server-verified` (all segments ACKed — the only state a green check may
claim) → `Offloaded` (YouTube copy verified, §8) — with device-copy
retention governed by backup state (§8.3). Transcript state is a
separate dot (`Transcript pending/done`) and is never conflated with
video verification.

## 7. Live helper — non-interruptive question bubbles

While recording, Potaeto may listen and occasionally surface one short
question/observation bubble, stream-chat style, in a corner overlay.
The user may ignore it, dismiss it, pin it, or answer it verbally. It
never speaks, never steals focus, and never blocks recording.

### 7.1 Pipeline

- One `getUserMedia` stream fans out to: preview, `MediaRecorder`
  (the diary), and a WebAudio tap. A track may have many sinks; create
  one `MediaStreamAudioSourceNode` and fan out. The live-tap module is
  **new**: refactor of the `streaming-stt.ts` approach to accept an
  external stream/source and never stop tracks it does not own. Do not
  reuse `speech.ts`/`duplex-client.ts` as-is (wrong shape: own-stream
  ownership, voice replies).
- VAD-pause chunking (reuse thresholds from `hands-free-controller.ts`,
  adapted): commit a chunk on ≥1.5 s silence after ≥8 s speech, or at
  12 s regardless.
- STT: batch Whisper on 8–12 s WAV chunks via the existing
  `/v1/voice/transcribe` on the user's own voice worker — **raw audio
  never leaves the user's host**. Finals only; never prompt on partials.
- Gating (client-side, before any network): helper enabled ∧ session
  ≥75 s ∧ ≥60 s since last bubble (with backoff, §7.3) ∧ pause detected
  ∧ ≥25 new words since last bubble ∧ no request in flight.
- `POST /v1/journal/live-bubble` (device-auth, following voice routes):
  last ~1500 chars of transcript, last 6 bubbles with engaged/ignored
  status, muted categories, session id. Server fetches ≤3 relevant
  memory nodes once per session (cached server-side per session),
  calls the configured LLM (existing provider registry; no local LLM is
  registered today), validates JSON output
  `{"action":"skip"|"bubble","category":"why|how_long|reflect|memory|example","text":"…"}`
  with ≤15 words enforced, category allowlist, and dedupe against the
  last 6 bubbles (token overlap >0.6 → reject).
- Latency budget: pause 1.5 s + STT 2–5 s + LLM 1–3 s ≈ bubble lands
  5–10 s after the pause, ~65–75 s cadence. Bubbles >20 s stale, or
  with >15 s of new speech intervening, are dropped client-side.

### 7.2 Prompt character

A curious friend, not a therapist: at most one ≤15-word why/how/
what-next question or gentle reflection ending in a check ("…am I
wrong?"). Memory references only as questions ("You mentioned X last
month — still true?"), only when the connection is clear, otherwise
ignored. Never diagnose or label. Garbled/topicless transcript →
return `skip`. Crisis/self-harm indicators → `skip` (safety handling
belongs to the summary flow, not live bubbles).

### 7.3 Anti-annoyance rules

- Max 5 bubbles per 10-minute session; first only after 75 s.
- Two consecutive ignored bubbles → interval doubles (60→120→240 s);
  repeated ignores auto-mute that category for the session.
- If the user is mid-flow (speech within the last 1 s) when a bubble
  would render, hold it silently; drop if still speaking 5 s later.
- ✕ dismisses (counts ignored); long-press mutes the category; pin
  keeps the bubble and counts as engaged for saving.
- If ≥8 s of speech begins within 45 s of a bubble, mark it *engaged*;
  the Q&A pair enters the next prompt context and permits one
  follow-up at ≥35 s. Heuristic + next-call LLM judgement; imperfection
  accepted.
- End of session: engaged Q&A pairs and pinned bubbles are saved into
  the nightly summary/memory write; ignored bubble text stays only in
  the session record, never long-term memory. Aggregate shown/ignored
  counts per category are kept for tuning.

### 7.4 Disable semantics and default

Toggle present on the pre-session screen **and** as a persistent pill
during recording. OFF means, verifiably: no PCM leaves the device for
the live tap, no live requests are opened, in-flight LLM calls are
aborted (generation counter), no memory fetch, banner "Live listening
off — recording only." Recording and post-session transcription are
unaffected. **Factory default OFF on first run** with explicit opt-in
copy ("snippets of your transcript go to your configured LLM provider;
audio stays on your server"); the choice is remembered afterwards and
the pill is always visible. If the helper is on but the server is
unreachable or slow (>2 s), it degrades silently to record-only with a
"bubbles paused" chip — no queued stale questions, no buffered audio
beyond the current segment.

## 8. Server life of an entry: transcribe, summarise, back up, offload

### 8.1 Transcription and summary

After manifest-complete ACK, a queued job (systemd-user-timer-drained
or scheduler workflow — builder picks the existing pattern that fits;
idempotency key = entry id + input hashes):

1. ffmpeg (absolute path in service `bin/`) extracts 16 kHz mono audio
   per entry; thumbnail from the first seconds.
2. Whisper via the voice worker (test `small.en` vs current `ggml-base.en`
   for journal-soft speech on the real host; word timestamps required
   so transcript clicks seek into video). Solo speaker: no diarization.
3. Nightly (or on-complete) LLM summary:
   `{facts, people, open_loops, one_verbatim_quote}` + mood/energy
   language → `MemoryService.add(kind="journal", source_ref=journal:<entry_id>)`
   via the existing `memory_journal` tool path. Raw transcript stays
   linked to the entry; memory stores the summary, not the rambling.
   LLM receives transcript text only — never media.
4. SQLite FTS5 over transcript + summary for search
   ("what did I say about X?"). Entry detail serves video via HTTP
   Range (extend the library streaming MIME map for `.webm`/`.mov`).

**Summary provider and consent (user decision §10.7).** Summaries and
live bubbles use the same already-configured provider/default routing
as the rest of Potaeto — no new provider, no new billing arrangement,
existing provider caps apply (one small summary call per entry).
Live-helper OFF (§7.4) stops **live listening only**; it does not stop
nightly summary processing, and settings copy must say exactly that
(two distinct toggles labelled "live listening while recording" and
"nightly summary"). If the provider is unreachable, the summary job
queues and retries idempotently; an entry is never silently left
unsummarised without its `Transcript pending`/`Summary pending` state
being visible.

**Crisis handling in the summary flow (user decision §10.10).** If the
transcript contains crisis/self-harm indicators: the entry is flagged
(flag visible on list and detail, supportive-resources block on the
detail view, sourced from a builder-maintained config the builder
verifies at build time); the summary excludes crisis verbatim quotes
and writes no crisis content to long-term memory; the rest of the
entry (transcript, search, other summary facts) works normally. The
live helper independently returns `skip` (§7.2).

**Voice worker extension (builder settlement).** The current
`/v1/voice/transcribe` returns text only (no word timestamps) and its
upload cap is below a 10-minute WAV. Phase 2 must therefore extend the
voice path used by this pipeline — word timestamps are a hard
requirement (§8.1 step 2) — via server-side extraction to compressed
audio (e.g. Opus ~64 kbps, ~5 MB/entry) and/or a raised internal-job
cap. The pipeline job calls the voice/STT layer directly rather than
depending on the browser-upload cap; keep the public endpoint's
existing behaviour for chat.

Transcription being down only delays the `Transcript pending` dot;
video ACKs are unaffected.

### 8.2 YouTube cold offload (video offsite copy)

- A nightly off-peak user systemd timer drains the offload queue,
  oldest first, at a pace the uplink comfortably bears (~150 MB/day
  clears in minutes even on a slow link). Server-initiated outbound
  HTTPS — inbound Caddy/tunnel limits do not apply.
- Upload via YouTube Data API v3 resumable upload
  (`videos.insert` has its own quota bucket: 100 uploads/day default,
  1 unit each — verified 2026). `privacyStatus` is set **explicitly to
  `private` on every insert** (omitting it now defaults to public).
  Title: date only. No transcript text in title/description/captions.
- **Account ownership (user decision §10.9):** a **dedicated journal
  Google account** (created or designated by the user) owns the
  YouTube offload channel and, if Drive is the §8.3 destination, the
  backup space. Only the account holder can do the browser-based
  setup, so phase 7 is gated on a user-executed checklist the builder
  writes (`modules/journal/docs/setup.md`): create/designate the account,
  publish the OAuth consent screen (avoids the 7-day refresh-token
  expiry of Testing mode), perform the test upload privately, and
  record the §8.3 bundle-encryption key in the user's password manager.
  Until that checklist is done, phase 7 builds against mocks/fakes;
  nothing in phases 1–6 waits on it. Trade-off accepted: one account
  compromise exposes both offsite copies — mitigated by bundle
  encryption, private-by-default uploads, scoped tokens, and revoke-on-
  suspicion runbook steps in the checklist.
- One-time setup (free): publish the OAuth consent screen (avoids the
  7-day refresh-token expiry of Testing mode), install
  `google-api-python-client` into the core venv (or hand-roll resumable
  upload with `requests`), store the refresh token in a `0600` env file
  beside existing secrets — never committed.
- Verify before marking done: `uploadStatus=processed`, privacy really
  private, duration/size match ffprobe; record YouTube video ID +
  SHA-256 + date in the DB (which is itself backed up, §8.3).
- **Local deletion under disk pressure only:** trigger when journal
  video exceeds 180 GB **or** the filesystem reaches 70% full,
  whichever first (audit: this is years away). Delete oldest-first,
  only YouTube-verified entries, only enough to fall back below ~65%,
  always keeping the newest 12 months local. Never delete an
  unverified upload; if auth/quota fails, the queue simply holds.
- Known accepted risk, stated plainly in UI/docs: YouTube transcodes —
  there is no bit-exact original download. Upload-early/delete-late
  means two independent copies exist for years; when local copies are
  finally pruned, the YouTube rendition is the surviving video copy.
  Audio + transcript (§8.3) survive regardless.

### 8.3 Backup and device-copy clearing (user decisions §10)

- A daily backup job (extending the existing backup pattern that today
  sweeps movement raw / wearables) captures per entry: audio,
  transcript (+word timestamps), summary, manifest + hashes, journal
  DB rows, YouTube ids. Video payloads are **excluded** (core-host-local +
  YouTube are their copies).
- The bundle is uploaded to a **free-tier offsite destination**
  (no card, no running cost; ~1–1.5 GB/year growth — builder verifies
  the chosen free tier's current terms at build time; Google Drive
  free quota and zero-cost object-storage free tiers are the candidate
  class). The offsite copy is encrypted at rest by the backup tooling
  or bundle encryption with a key held only on the core host (`0600`) and
  recorded by the user in their own password manager at setup.
- An entry becomes **backup-verified** only when the offsite bundle
  containing it has been uploaded and list/read-back verified.
- **Device copies are cleared as soon as backup is verified** (user
  decision §10.1): an ACKed-but-unverified segment is never deleted
  from a device; once backup-verified, the device deletes its local
  segment copy at next sync/foreground. Residual risk accepted and
  documented: between device-clear and YouTube-verify, a core-host-disk
  death loses that entry's *video* while its words and voice survive
  offsite. Nightly job order (offload drain before backup bundle
  build) minimises this window.
- If backup/offload fails repeatedly, device copies simply accumulate
  against the vault caps (§6.2) with escalating factual warnings —
  never silent deletion.
- **Deletion propagation (user decision §10.8):** deleting an entry
  enqueues tombstones — a YouTube delete-and-verify task (prompt,
  drained ahead of routine offload) and a backup purge completed
  within one weekly backup cycle (≤7 days). Bundle granularity
  (per-entry bundles vs daily monolith rebuild/prune) is the builder's
  choice (§13); the ≤7-day bound and the visible "deletion pending
  backup purge" state (§5) are not discretionary.

## 9. Reminders

Three independent paths; any one firing is enough, none may block recording:

1. **Telegram (existing):** scheduler workflow with daily `notify` step
   at the configured time (default 21:30 in the user's configured
   timezone). **Tap target (user decision §10.11):** on the phone the
   message link deep-links into the **Android app's record screen**
   (app-link/custom-scheme intent filter — to be added; the manifest
   has none today) so phone recordings always land in the durable
   native vault; on the laptop the same reminder opens the browser PWA
   via the tunnel URL. A phone tap must never silently land in the
   best-effort browser vault.
2. **Calendar (new, zero-cost):** Potaeto serves a subscribable `.ics`
   feed (recurring daily event with alarm) that the user subscribes to
   once from their phone calendar. Read-only capability URL with a
   revocable token (calendar clients cannot send auth headers) —
   builder specifies token generation/revocation. Feed lag on some
   calendar providers is hours; the other two paths cover punctuality.
3. **On-device alarm (new):** Tauri scheduled local notification
   (daily recurrence) re-armed on boot via a receiver cloned from the
   movement plugin's pattern. The user grants exact-alarm + battery-
   optimisation exemption (§10.4) for a punctual ping; onboarding copy
   explains why. This is the reminder that works with the core host down.

Missed-day handling: one gentle next-morning nudge, then silence.
Compassionate streak ("5 of last 7 days"), automatic freeze on a miss,
10-second catch-up note counts. No red broken chain, no nag loops.

## 10. Decisions recorded (user, 2026-12-13)

1. **Post-ACK device retention:** device copy cleared **as soon as backup
   is verified** (§8.3) — not on mere ACK, no fixed-day grace.
2. **Vault caps:** phone **1 GB**, laptop **15 GB**; at full, stop
   cleanly, never overwrite un-backed-up segments (§6.2).
3. **Laptop HTTPS:** tunnel HTTPS domain also at home (§4).
4. **Reminder reliability:** grant Android exact-alarm + battery-
   optimisation exemption (§9.3).
5. **Backup destination:** offsite **free** copy for audio+transcripts
   (§8.3); cost remains zero out-of-pocket.
6. **Retention:** always; **cost:** nothing out of pocket (§3).
7. **Summary/bubble provider (builder-check Q1):** the same
   already-configured Potaeto provider/default routing; live-helper
   OFF stops live listening only and never silently disables nightly
   summaries; settings keeps the two consents visibly distinct (§8.1).
8. **Deletion (builder-check Q2):** delete **everywhere** — local and
   device copies immediately, YouTube via API delete-and-verify
   promptly, offsite backup purged within one cycle (≤7 days) (§5, §8.3).
9. **Google account (builder-check Q3):** a **dedicated journal
   account** owned by the user; the user personally performs the
   browser-only setup (OAuth publish, test upload, encryption-key
   recording in their password manager) from a builder-written
   checklist; phase 7 is gated on it, phases 1–6 are not (§8.2).
10. **Crisis handling (builder-check Q4):** flag the entry, no crisis
    verbatim quote and no crisis content in long-term memory, support
    resources shown on the entry; everything else normal (§8.1).
11. **Telegram tap target (builder-check Q5):** phone taps deep-link
    into the Android app's record screen; laptop taps open the PWA (§9).

Defaults adopted by the builder where the user delegated: live helper
factory-default OFF with remembered opt-in (§7.4); phone/laptop same-day
sessions are separate entries (§6.3); drain order YouTube-before-backup
(§8.3); all other builder-discretion items are called out in §13.

## 11. Data model (builder finalises names/numbers)

**Server (SQLite, next migration after 0030):**

- `journal_entries`: id (UUID), device_id, session_id, `captured_at`
  (device wall clock), `received_at`, timezone offset at capture,
  duration_sec, modality (`video`|`audio_only`), prompt_id/text,
  energy_1_10, mood_1_5, state (§6.4), segment_count, media paths/hash
  root, transcript (text + word-timestamp JSON + model id/version) or
  file reference, summary fields, `summary_memory_ref`, FTS-indexed,
  youtube_video_id + `offloaded_at`, `backup_verified_at`,
  `deleted_at`. Unique `(device_id, session_id)`.
- `journal_segments`: entry FK, seq, segment_id
  (`deviceId:sessionId:seq`), codec/ext, bytes, sha256, path,
  `acked_at`. Unique sha256 per entry; server-side dedupe by sha256.
- FTS5 virtual table over (summary, transcript).
- Settings: reminder time + timezone, live-helper default, vault caps
  are device-side (§6.2 constants, user-visible read-only in UI).

**Device vault (phone):** native SQLite mirroring the movement shape —
`sessions` + `segments(seq, path, sha256, bytes, state, acked,
backup_cleared)`. **Laptop:** OPFS directory per session + manifest
JSON with the same fields. Both manifests are self-describing enough
that an "Export vault" folder/ZIP (segments + manifest + hashes) can
re-ingest into a future server by hash-addressed dedupe — the
core-host-dies-permanently migration path.

## 12. Reuse map (what already exists — do not rebuild)

| Need | Existing | Path |
|---|---|---|
| Native WAL queue + ack watermark | MovementStore | `src-tauri/plugins/tauri-plugin-movement/.../MovementStore.kt` |
| Uploader retry/4xx/advance-guard | Uploader | `.../movement/Uploader.kt` |
| Boot re-arm + watchdog | BootAndClockReceiver | `.../movement/BootAndClockReceiver.kt` |
| Streaming staging + atomic rename | Library storage/upload | `apps/orchestrator/app/library/storage.py`, `upload.py` |
| Range media serving | Library streaming | `apps/orchestrator/app/library/streaming.py` (extend MIME map) |
| Batch Whisper STT | Voice API | `apps/orchestrator/app/api/voice.py` (`/v1/voice/transcribe`), `app/voice/stt.py` |
| VAD/pcmToWav/chunk patterns | Hands-free controller | `src/lib/voice/hands-free-controller.ts` |
| Memory journal write | Memory tools/service | `app/memory/tools.py` (`memory_journal`), `app/memory/service.py` |
| Scheduler + Telegram notify | Workflows | `app/scheduler/runner.py`, `app/workflows/steps.py` (NotifyStep) |
| Health split | Health API | `app/api/health.py` (`/v1/live`, `/v1/health`) |
| Storage persist/estimate UI | Persistence | `src/lib/storage/persistence.ts`, `StorageStatus.tsx` |
| Offline shell / outbox sync | PWA core | `public/sw.js`, `src/lib/core/sync.ts` (note: sync whitelist is message/entity/memory only — journal uses dedicated endpoints, not a new sync entity, in v1) |
| OPFS worker (unwired) | Storage | `src/lib/storage/opfs-worker.ts` |

## 13. Explicitly left to the builder

- Exact endpoint shapes, migration number (next after 0030), plugin
  naming/skeleton following the movement plugin's structure.
- Whisper model choice after a measured test on the real host
  (`small.en` preferred; fall back by measurement, not preference).
- Segment-restart recorder overhead measured on the real phone
  (30 s standalone segments via stop/start; if boundary gaps are
  audible/visible, switch to in-segment chunk accumulation with
  finalise-at-30 s — crash-loss bound unchanged).
- ICS capability-token generation/revocation mechanics.
- Offsite free-tier destination final verification (current free
  quota, no-card signup, API access for unattended upload) — §8.3.
- YouTube OAuth project publishing runbook (§8.2 — builder writes the
  `modules/journal/docs/setup.md` checklist; the *user* executes the
  browser-only steps) and venv dependency placement following repo
  conventions.
- Backup bundle granularity for ≤7-day purge (§8.3): per-entry bundles
  vs daily monolith rebuild/prune.
- Whether transcription/summary runs as scheduler workflow vs systemd
  user timer — pick the pattern the host already proves, per job.
- Live-bubble memory-node cache location/TTL server-side (§7.1).

## 14. Verification criteria (definition of done for v1)

1. Kill the Android app mid-recording: reopening recovers to the last
   sealed segment; test loses ≤30 s.
2. Core host powered off for a full day: phone records, reminder fires
   on-device, entries sync and verify when the core host returns — zero manual
   steps.
3. Corrupt one uploaded byte: server rejects on hash, device copy
   retained, retry after fix ACKs as duplicate-safe.
4. Whisper worker stopped: entries reach Server-verified with
   "Transcript pending"; restarting drains the queue oldest-first.
5. Server disk guard: at <500 MB free, uploads get `507`, nothing ACKs,
   device badges show exact held days/size.
6. Live helper OFF (factory default): network capture shows no live
   audio/LLM traffic during recording; recording + later transcription
   unaffected. ON: bubbles ≤15 words, ≥60 s apart, max 5/session,
   stale ones dropped; engaged Q&A appears in the summary.
7. Vault caps: phone at 1 GB stops cleanly mid-evening without losing
   a sealed segment; laptop OPFS quota warning path exercised.
8. Backup: entry backup-verified only after offsite read-back; device
   copy clears afterwards and not before (log/state assertion in test).
9. YouTube offload (test channel/video): private by explicit flag,
   processed status verified, DB holds id+hash before eligibly
   deletable; local deletion never fires outside §8.2 triggers.
10. Laptop recording from the tunnel HTTPS origin at home works
    (secure-context check in the record screen, with an honest error
    if ever opened over plain HTTP).
11. Existing suites still pass: web (vitest), orchestrator (pytest),
    plus new journal tests at the same seams (uploader, ingest,
    pipeline, bubble validation).
12. Summary consent split: with live helper OFF, a recorded entry still
    gets summarised via the configured provider (state visible if the
    provider is down and the job queued); settings copy distinguishes
    the two toggles. No journal text goes to any non-configured provider.
13. Crisis fixture: an entry with crisis indicators is flagged, its
    summary/memory write contains no crisis verbatim quote or crisis
    content, and the detail view shows the resources block.
14. Delete propagation: deleting an entry purges local/device copies,
    enqueues and completes the YouTube delete-and-verify tombstone
    (mock-verified until the §8.2 user checklist is done), shows
    "deletion pending backup purge", and the offsite copy is gone
    within one backup cycle (≤7 days) in the purge test.
15. Telegram phone tap opens the Android app record screen (device
    test with the intent filter installed); laptop tap opens the PWA.
    Phase 7 acceptance (real upload/backup) is gated on the user
    completing `modules/journal/docs/setup.md`; mocked acceptance precedes it.

## 15. Phasing hint for the plan (not a commitment)

1. Server: schema, segment ingest + manifest, entry APIs, media serving.
2. Pipeline: ffmpeg audio/thumbnail, Whisper transcript, FTS, summary → memory.
3. Web+PWA: record screen, OPFS vault, upload/sync, `/journal` UI, states.
4. Android: native segment store plugin + boot recovery + scheduled reminder.
5. Live helper: tap module, gating, bubble endpoint, overlay UI, toggle.
6. Reminders: scheduler Telegram job, ICS feed.
7. Nightly jobs: YouTube offload queue, backup bundle + offsite upload,
   device-clear propagation, deletion tombstones. Gated on the user
   completing `modules/journal/docs/setup.md` (§8.2); built against mocks first.
Each phase independently testable; 1–3 alone is a shippable journal.
