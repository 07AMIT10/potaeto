# Wearables Config-Driven Capture + Body Analysis — Design

Date: 2026-12-10 · Status: approved direction (user), pending implementation phases below
Branch: `wearables-iteration-1` · Builds on commits through `166947c`

## Intent

The watch is a battery-first sensor capture device. All behaviour is configured from the
server (`core-host`) so the watch app is (almost) never reinstalled. All heavy analysis runs
server-side. The Potaeto app consumes body-analysis summaries (sleep, activity, HR/HRV
trends) read-only.

Why now: capture, wearing-gating, manual sync and server DSP are proven on device. The
missing pieces are (a) backend-owned configuration with an honest applied/desired state,
(b) bounded-memory DSP + daily/burst rollups, (c) a body-data product surface instead of a
debug console.

## Goals

1. One more APK (0.4.0) bakes a *generic* config parser + fetch/ack transport. After that,
   every sampling/sync/analysis knob changes from the backend with zero reinstalls.
2. Bounded-memory, incremental server DSP: burst rollups at ingest/analyze time, daily
   rollups merged correctly (pooled HRV, not averaged averages), trend/series endpoints.
3. Defensible v1 body metrics from existing data: sleep/wake (HDCZA-style), activity
   minutes + steps/cadence (ENMO), quality-gated HR spots and PRV-RMSSD trends.
4. Dashboard answers "how is my body / is my watch keeping up?" in 5 seconds, with honest
   freshness, signal-quality labels, and desired-vs-applied config state.
5. Agent integration: read-only wearables tools + a short body-awareness prompt line +
   nightly episodic memory, following the existing movement/telemetry patterns.

## Non-goals / anti-goals

- No clinical claims: no sleep staging from sparse PPG bursts, no LF/HF from 20 s windows,
  no "stress level" — personal-baseline trend language only.
- No phone companion app, no Health Services dependency, no new sensor streams in Phase 1.
- Anti-goal: a config knob that bricks capture, drains the battery in a day, or silently
  never applies. Every knob is server-validated, watch-clamped, acked, and visible.

## Constraints (measured)

- Watch: 1.28 GB free storage, ~1–2 MB/h compressed → ~3–4 weeks pooling; battery is the
  real limit (~7.5 mA quiet window, ~10.7 mA doze-inclusive with 30 min sync).
- PPG duty cycle today: 20 s per 15 min (2.2%). Cardiac metrics are sampling-bound.
- Server: `potaeto-core` single worker; hit its old 512 MB cap during 600-chunk DSP
  (mitigated to 1G drop-in; the real fix is bounded streaming DSP, Phase 2).
- Privacy: repo must stay publishable (no real hosts/IPs/names in docs or code).

## Key decisions (from research + audits)

### Configuration is desired state, not commands

- `set_config` commands keep working for the current 0.3.0 build and as a wake-hint, but
  the source of truth becomes a per-device versioned config (`wearable_device_configs`,
  migration 0028) with monotonic `config_revision`, full-snapshot history, rollback.
- Config rides radio windows that already exist: piggyback on every sync/upload, optional
  standalone poll (default off), manual SYNC NOW always fetches (fix the radio-skip path).
- Watch acks applied/deferred/rejected per key; dashboard shows Desired vs Applied.
  Partial application (restart-required keys deferred to next capture start) is first-class.
- Server spec table (`app/wearables/config.py`) is the single validator; watch
  `WatchConfig.kt` mirrors bounds with a spec test. Hard battery guardrails on the server
  (PPG duty ≤10%, FIFO latency ≤3000 events, radio intervals 0 or ≥15 min) can never be
  overridden; softer ones need an explicit aggressive flag.
- Re-pairing resets the config cursor (same trap already fixed for command sequences).

### Algorithms v1 (existing data, literature parameters frozen)

- Sleep/wake: HDCZA-style (van Hees): 5-min rolling arm angle <5°, ENMO 30 s epochs,
  noon-to-noon assignment, rescoring isolated wake ≤1 min. Outputs TST/SE/WASO/awakenings/
  regularity. No stages. Cole-Kripke/Sadeh not used (ActiGraph-count-trained; not portable).
- Activity: ENMO 5 s→60 s; Migueles wrist thresholds (sedentary <50 mg, light 50–110,
  moderate 110–440, vigorous ≥440); steps/min + 3-min median cadence; bouts ≥10 min MVPA
  (≤2 min allowance), sedentary ≥30 min. Wrist MVPA/kcal are indices, not truth.
- Cardiac spots: FFT + autocorrelation consensus (≤5 bpm), accel-RMS gate (a desk-session outlier
  becomes a regression fixture), a heart-rate-sensor divergence flag.
- HRV: PRV-RMSSD only with ≥15 IBIs, <20% corrected, HR 40–180; pooled via mergeable
  sums (Σibi, Σsucc², n) — never averaged. No SDNN-as-5-min, no LF/HF at 20 s.
- Every metric carries coverage % + quality tier; aggregates below 70% coverage = null.
- Phase 2 unlocks (config-only): 60 s PPG bursts 3–4/hr (real RMSSD class, marginal
  respiration), nocturnal burst mode. Phase 3 (new streams): continuous nocturnal PPG,
  SpO2 (verify PAH8011 red/IR first), skin temp.

### DSP architecture

- Streaming loader (per-chunk line iteration, `array('d')` per stream, ignore streams
  dropped at the edge), mergeable accumulators (Welford, bucketed min/max/mean).
- Burst rollups at analyze time; daily rollups merged from bursts; nightly scheduler job
  (`wearables.daily.v1`) recomputes dirty days + writes episodic memory + retention prune.
- `POST /analyze` becomes async (202 + single-flight lease + rate limit); GET serves cache
  with `stale` flag instead of computing inline.

### App integration

- Agent tools `app/tools/wearables.py` mirroring MovementTools (read-only, capped, no GPS
  coords in tool payloads, interactive turns only).
- One-line body awareness in prompt context (opt-in flag, fail-open).
- Nightly episodic memory per day (`source="wearables_daily"`, idempotent upsert).

### Dashboard

- Landing = Today (sleep last night, activity, recovery) + freshness banner + day timeline;
  device/pairing/actuation demoted to a collapsed advanced section.
- Config panel replaces preset buttons: desired vs confirmed, effective radio cadence,
  guardrail warnings in plain language.
- Perf: lazy-load chart (uPlot), drop CoreProvider from this route, query cache + abort,
  poll commands only while pending, URL state for device/session.

## Rollout

1. Server 0028 + config endpoints + dashboard panel → deploy to `core-host` (0.3.0 unaffected).
2. Watch 0.4.0 once (generic parser, forceRadio fix, poll worker intervals, real version
   reporting, re-pair cursor reset). Verify: dashboard PUT → watch applies → ack visible.
3. Streaming DSP + burst/daily rollups + async analyze → backfill → trend endpoints.
4. Body analytics v1 (sleep/activity/cardiac gating) + agent tools + memory + dashboard today view.
5. Validation: scripted protocols (treadmill cadence, desk-typing artifact, supine rest vs
   chest strap), 14-night diary self-check, sensitivity analysis; battery re-benchmark.

## Open risks

- Sleep/wake individual-night accuracy is wide (literature LoA ±200 min); ship group-honest
  copy and coverage tiers, never false precision.
- RMSSD from PRV has large individual error; trends within a person only.
- Off-wrist must never masquerade as sleep (wear gate in every epoch).
- Server memory until streaming DSP lands: keep 1G drop-in; big re-analyzes stay manual.
