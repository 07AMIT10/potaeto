# Wearables Config-Driven Capture + Body Analysis Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the watch fully backend-configurable (one last APK), bound the server DSP, add burst/daily rollups, ship defensible v1 body analytics (sleep/wake, activity, gated HR/HRV), and surface them in the Potaeto dashboard and agent context.

**Architecture:** Desired-state config on the server (`wearable_device_configs`, revisioned, acked) fetched inside existing Wi-Fi windows; streaming/mergeable DSP producing burst + daily rollups; async analysis via the durable scheduler; read-only agent tools + prompt awareness line; Today-first dashboard.

**Tech Stack:** Kotlin (Wear OS 2 / API 28), Python FastAPI + SQLite, Next.js static export, uPlot.

**Spec:** `modules/wearables/docs/config-driven-body-analysis-design.md`

## Global Constraints

- Repo stays publishable: no real hosts/IPs/names/secrets in code, docs, tests, commits.
- Watch bounds are hard (server validation mirrors them; watch clamp is the last line).
- Radio intervals: `0` (manual) or 15..180 min — never 1..14.
- PPG duty ≤10% hard cap; FIFO latency ≤3000 events at stated period.
- No clinical claims in UI copy; every metric carries coverage + quality tier.
- Existing wire formats stay backward compatible (manifest additive fields only).

## Review Focus

- Config PUT while watch offline for days, then radio window: watch must coalesce to latest revision only.
- Re-pair creates a new device row: old revision/sequence cursors must not ignore new commands/config.
- Off-wrist/charging epochs must never be scored as sleep.
- 600-chunk re-analysis must stay under ~250 MB RSS (streaming DSP regression test).
- Desk-motion PPG bursts (false ~157 bpm) must be rejected by the accel-RMS/consensus gates.

---

### Task 1: Server config foundation (migration 0028 + spec + endpoints)

**Files:**
- Create: `apps/orchestrator/app/db/migrations/0028_wearable_device_configs.sql`
- Create: `apps/orchestrator/app/wearables/config.py` (CONFIG_SPEC, validator, guardrails)
- Modify: `apps/orchestrator/app/db/repositories/wearables.py` (`WearableConfigRepo`; reuse `_validate_set_config` patterns)
- Modify: `apps/orchestrator/app/api/wearables.py` (GET/PUT/ack/history/rollback, overview extension)
- Test: `apps/orchestrator/tests/test_wearables_repo.py`, `tests/test_wearables_api.py`

**Interfaces:**
- Consumes: existing `devices` table, `WearableCommandRepo` ownership checks, `set_config` allowlist ranges.
- Produces: `WearableConfigRepo.get_effective/put/ack/history/ensure_seeded`; envelope `{device_id, config_revision, config_schema, config_sha256, min_app_version_code, config}`; legacy wake-hint command enqueue on PUT for pre-0.4 devices.

- [ ] Write failing repo tests: seed defaults, PUT bumps revision + history row, identical PUT no-op, stale `base_revision` 409, invalid/out-of-range 400, battery guardrail 422 without `force_aggressive`.
- [ ] Run tests, confirm red.
- [ ] Implement migration + spec + repo + endpoints.
- [ ] Run backend wearables tests + ruff; commit.

### Task 2: Dashboard config panel (desired vs applied)

**Files:**
- Modify: `src/lib/wearables/api.ts`, `src/lib/wearables/types.ts` (full summary keys, device config types)
- Modify: `src/components/wearables/WearablesShell.tsx` (config panel replacing preset buttons)
- Test: `src/components/wearables/wearables.test.tsx`, `src/lib/wearables/api.test.ts`

**Interfaces:**
- Consumes: Task 1 endpoints; existing command-polling/expiry UI.
- Produces: `getDeviceConfig/putDeviceConfig/getConfigHistory/rollbackConfig`; panel sections (Capture, PPG & HR, Wrist gating, Sync & radio, Battery, Analysis) with bounds from server spec metadata.

- [ ] Write failing tests: panel renders desired vN vs applied status; Save PUTs exact partial payload; unsupported keys disabled.
- [ ] Run tests, confirm red.
- [ ] Implement client + panel; keep one legacy-device test (PUT enqueues subset command).
- [ ] Run `tsc --noEmit` + vitest; commit. Deploy: rsync orchestrator + rebuild web export to `core-host`, restart core, verify `/v1/live` 200.

### Task 3: Watch 0.4.0 generic config parser + transport

**Files:**
- Create: `apps/wear/.../transport/WatchConfig.kt`, `WatchConfigSpecTest.kt`
- Modify: `Prefs.kt` (cfg_* keys, commit writes), `core/UploadClient.kt` (getConfig/ackConfig), `transport/Uploader.kt` (`fetchAndApplyConfig`, `forceRadio`, shared apply path), `transport/CommandPollWorker.kt` (interval-aware), `acquisition/Collector.kt` (cfg seam, wrist thresholds setter), `acquisition/CollectionService.kt` (cfg reads, battery gates), `capability/SensorInventory.kt` + manifest version (real versionCode), `ui/MainActivity.kt`/`SettingsActivity.kt` (read-only toggles, cfg line), `ui/PotaetoWatchFaceService.kt` (footer cfg)
- Test: existing JVM suites + new spec tests

**Interfaces:**
- Consumes: Task 1 envelope + ack contract; existing `Prefs` materialised keys (unchanged consumers in Phase 1).
- Produces: applied/pending bundles, `cfg_last_result` for UI, `config_revision` in session manifest.

- [ ] Write failing tests: strict parse (unknown ignored, wrong-type rejected per-key), clamp equality with server spec, manual/periodic plan, re-pair cursor reset.
- [ ] Run tests, confirm red.
- [ ] Implement parser, transport, apply classes (live/restart), forceRadio, poll worker intervals, version reporting.
- [ ] Run gradle tests + assemble; sideload; on-device verify: dashboard PUT sync=30 → applied + ack + face/UI shows cfg; PUT manual → periodic cancelled.

### Task 4: Streaming DSP rewrite (bounded memory)

**Files:**
- Modify: `apps/orchestrator/app/wearables/processing.py` (`_load_stream_samples` → per-chunk iterator, `array('d')`, ignored streams counted not retained; Welford/bucket accumulators)
- Test: `apps/orchestrator/tests/test_wearables_processing.py` (golden summaries unchanged), RSS subprocess test (skip-able), corrupt chunk isolation tests

**Interfaces:**
- Consumes: existing chunk files + receipts; produces byte-identical summary JSON for existing fixtures.
- Produces: `iter_chunk_samples()`, mergeable accumulator helpers reused by Task 5.

- [ ] Write golden/RSS failing tests.
- [ ] Implement streaming rewrite.
- [ ] Run full backend suite + ruff; benchmark 600-chunk copy on `core-host` staging DB (RSS + time); commit + deploy.

### Task 5: Burst + daily rollups, async analyze, retention

**Files:**
- Create: migration `0029_wearable_rollups.sql` (`wearable_burst_rollups`, `wearable_daily_rollups`)
- Modify: `app/wearables/processing.py` (per-burst results with merge_json), `app/db/repositories/wearables.py` (rollup repos), `app/api/wearables.py` (`POST /analyze` 202 single-flight + rate limit; GET analysis `stale` flag; `GET /daily`, `GET /trends`, `GET /series`), `app/wearables/jobs.py` (nightly job), `app/main.py` (seed job), `app/cli.py` (backfill)
- Test: repo/API tests for pooling math, single-flight, rate limit, daily/tz bucketing

**Interfaces:**
- Consumes: Task 4 streaming loader/accumulators.
- Produces: pooled HRV (`Σibi, Σsucc², n`), steps with reboot-reset handling, worn/active minutes from offbody.

- [ ] Write failing tests (pooling correctness vs naive merge, single-flight, stale flag).
- [ ] Implement migration, rollup compute, endpoints, nightly job, backfill.
- [ ] Run suites; backfill staging copy; verify daily rows vs session summaries; deploy.

### Task 6: Body analytics v1 (sleep/wake, activity, cardiac gating)

**Files:**
- Create: `apps/orchestrator/app/wearables/body.py` (ENMO epochs, HDCZA sleep, activity minutes/bouts, cardiac burst gating)
- Modify: `app/wearables/processing.py` (wire body metrics into daily rollups with coverage/quality/algorithm_version)
- Test: `tests/test_wearables_body.py` (synthetic accel fixtures: inactivity bout, fragmented night, desk-motion PPG rejection, off-wrist ≠ sleep)

**Interfaces:**
- Consumes: Task 5 rollups + streaming epochs; produces per-day sleep/activity/cardiac fields consumed by Tasks 7–8.

- [ ] Write failing fixture tests from the researched parameter set (angle <5°, ENMO thresholds, ≥15 IBIs, <20% corrected, FFT/autocorr ≤5 bpm).
- [ ] Implement body.py; run on staging copy of real data; sanity-check outputs (TST plausibility, rejection rate).
- [ ] Commit + deploy.

### Task 7: App integration (agent tools, prompt line, nightly memory)

**Files:**
- Create: `apps/orchestrator/app/tools/wearables.py` (mirror MovementTools: summary/trend/get/daily, capped, no GPS coords)
- Modify: `app/agent/factory.py` (interactive-only registration), `app/agent/context.py` (body awareness line, opt-in flag), `app/wearables/jobs.py` (nightly memory write via MemoryService)
- Test: tool unit tests (foreign id ≡ missing, caps), context line fail-open test

- [ ] Write failing tests. [ ] Implement. [ ] Run suites; commit + deploy.

### Task 8: Dashboard Today view + UX/perf fixes

**Files:**
- Modify: `src/components/wearables/WearablesShell.tsx` (Today landing, freshness banner, day timeline, demoted advanced section), `WearablesChart.tsx` (lazy via next/dynamic, rAF-throttled resize, a11y semantics), `src/app/wearables/page.tsx` (drop CoreProvider → lightweight server-url hook), `src/lib/wearables/api.ts` (cache/dedup/abort, poll-while-pending)
- Test: component tests (freshness states, today cards, config panel states)

**Interfaces:**
- Consumes: Task 5 `/daily` + `/trends`; produces the user-facing surface. Chart point cap mirrors server downsampling.

- [ ] Write failing tests. [ ] Implement. [ ] Run tsc + vitest; build web export; deploy; manual UX pass (loading/empty/error/stale states).

### Task 9: Validation + battery re-benchmark

- Scripted protocols: treadmill cadence vs steps, desk-typing HR false-positive rate, supine rest HR/HRV sanity, off-wrist pause/resume timing.
- 14-night diary self-check if available; sensitivity ±20% thresholds.
- Re-run discharge benchmark with final cadences (manual vs 60 min) from hardware charge counter; record in HANDOFF + agent-memory.
- Full suites (backend, web, wear) + PII scan; final journal.

## Sequencing

Tasks 1→2→3 are the config critical path (server first, then dashboard, then the one APK).
Task 4 before Task 5 (backfill reuses the streamer). Tasks 6→7→8 build on rollups.
Task 9 closes the loop. Each task commits independently and deploys without breaking prod.
