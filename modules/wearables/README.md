# Wearables

Repository docs: [Architecture](../../docs/ARCHITECTURE.md) · [Patterns](../../docs/PATTERNS.md) · [Module guide](../../docs/MODULE_GUIDE.md) · [Module catalog](../../docs/MODULES.md).

Wearables owns the Wear OS edge-node capture app (`apps/wear`) and the server-side
wearable pipeline at `/v1/wearables`: session/chunk ingestion, immutable chunk
storage, body analytics, desired-state device configuration, downlink commands,
voice notes, the dashboard, and read-only agent tools.

## Owned surfaces

- Backend: `apps/orchestrator/app/modules/wearables/`
- Backend tests: `apps/orchestrator/tests/test_wearables_*.py`
- Frontend: `src/modules/wearables/`, `src/app/wearables/page.tsx`
- Native watch app: `apps/wear/` (Kotlin, Wear OS 2 standalone, `minSdk 26`, `targetSdk 28`)
- Manifest: `modules/wearables/module.toml` (depends on `memory`, `notes`, `voice`; no frontend module deps)

## Public API

Backend package exports (`apps/orchestrator/app/modules/wearables/__init__.py`):

- `WearablesStore` — content-verified chunk/audio disk store.
- `WearableDailyRollupRepo` — daily rollup reads.
- `analyze_and_persist`, `analyze_pressure_samples` — DSP/body analysis entry points.
- `ensure_wearables_daily_job`, `disable_wearables_daily_jobs` — nightly job lifecycle.
- `WearablesTools` — agent tool provider.

### Device-facing endpoints (`/v1/wearables`, `require_device`)

- `GET /health` — connectivity/device identity and server time.
- `PUT /inventory`, `GET /inventory?device_id=` — capability/sensor snapshot.
- `POST /sessions` — idempotent session manifest registration (`201`/`200`/`409`).
- `PUT /sessions/{session_id}/chunks/{chunk_id}` — gzip NDJSON upload with
  `X-Potaeto-SHA256`, `X-Potaeto-Stream`, `X-Potaeto-Sequence`, `X-Potaeto-Samples`
  (optional first/last elapsed and UTC headers); exact replays are idempotent.
- `POST /sessions/{session_id}/complete` — seal the session and schedule background analysis.
- `GET /sessions/{session_id}` — metadata plus chunk receipts (never file paths).
- `GET /sessions?limit=&offset=&from=&to=&status=` — user-scoped session list.
- `POST /commands` / `GET /commands?after=&limit=` / `POST /commands/{id}/ack` —
  allow-listed pull-based downlink (`haptic_pattern`, `show_prompt`,
  `dismiss_prompt`, `stop_session`, `set_config`).
- `POST /pair-code` — mint a one-time watch pairing code.
- `GET /config`, `POST /config/ack` — watch desired-config fetch and applied/rejected ack.
- `POST /audio`, `GET /audio`, `GET /audio/{clip_id}.wav` — chained opt-in voice-note
  clips and background transcription into Notes.

### Dashboard endpoints (`require_device`)

- `GET /overview` — devices, inventories, sessions, fresh analytics, commands, audio
  clips, and device config statuses.
- `GET /sessions/{id}/analysis`, `POST /sessions/{id}/analyze` — cached/async DSP summary
  and downsampled series (`202` when a background compute is pending).
- `GET /daily`, `GET /trends`, `GET /series` — daily rollups, weekly metric trends, and
  bucketed raw-stream series.
- `GET /config/spec` — server config spec metadata for dashboard forms.
- `GET/PUT /devices/{device_id}/config`, `GET .../config/history`,
  `POST .../config/rollback` — revisioned desired-state config with optimistic
  `base_revision`.
- `GET /commands/history` — recent commands and watch replies.

### Frontend API and UI

- `src/modules/wearables/lib/api.ts` — `createWearablesApi(baseUrl)` with typed
  overview/analysis/daily/trends/series/config/audio methods, in-flight GET dedup,
  abort signals, and `WearablesApiError` status handling.
- `src/modules/wearables/lib/types.ts` — wire types for sessions, analyses, commands,
  configs, rollups, audio clips.
- Components (`src/modules/wearables/components/`): `WearablesShell`,
  `WearablesTabs`, `TodayTab` (freshness banner, trends, timeline), `SessionsTab` +
  lazy `WearablesChart` (uPlot), `VoiceNotesTab`, `WatchTab`, `DeviceConfigPanel`
  (desired vs applied config, history, rollback), `FreshnessBanner`.
- Agent tools (`tools.py`, interactive-only via `include_wearables`):
  `wearables_summary`, `wearables_trend`, `wearables_daily`, `wearables_sessions`.
  `wearables_rollup` is registered only in the job registry (`include_wearables_jobs`).

### Watch app (`apps/wear`)

- **Watch app:** standalone Kotlin app (`com.potaeto.wear`): `CollectionService`
  (foreground service, wake locks, FIFO batching, chunk rotation), `Collector`/
  `WatchConfig` (strict server config parser + clamps, optical-mode coordination,
  wrist/worn fusion gates, battery shedding), `TokenVault` (Keystore AES/GCM),
  `UploadWorker`/`Uploader` (chunked Wi-Fi sync with retry), `CommandPollWorker`,
  voice-note recorder, haptics, prompt activity, shortcuts, and watch face.
  Intents: `ACTION_PAIR`, `ACTION_EXPORT_INVENTORY`, `ACTION_RUN_PROBE`.

## Key concepts

- **Immutable compressed chunks:** high-rate samples live as validated NDJSON v1
  gzip files on disk (mode `0600`); SQLite stores manifests, receipts, and derived data.
- **Desired-state config:** server spec (`config.py`, `CONFIG_SPEC`) validates every
  key and hard guardrail; the watch parses, clamps, applies, and acks revisions.
- **Bounded streaming DSP:** analysis streams chunk files into burst and daily rollups
  (pooled HRV sums, never averaged RMSSDs), plus body analytics (sleep/wake, activity,
  gated HR/HRV). Legacy and streaming paths share golden fixtures.
- **Async single-flight analysis:** `complete` returns quickly; `POST /analyze` may
  return `202 pending`; `GET /analysis` serves fresh cache or a stale cache while a
  background recompute runs; the first-ever compute runs synchronously.
- **Health/body metrics are experimental personal sensing, not clinical claims.**

## Commands

```bash
python3 scripts/modules.py test wearables                 # backend + frontend tests
python3 scripts/modules.py test wearables --backend
(cd apps/orchestrator && uv run --extra dev pytest tests/test_wearables_api.py -q)
npx vitest run src/modules/wearables
(cd apps/wear && ./gradlew :app:testDebugUnitTest)        # watch JVM tests
(cd apps/wear && ./gradlew :app:assembleDebug)            # debug APK
(cd apps/orchestrator && uv run python -m app.cli pair --user u_local)
(cd apps/orchestrator && uv run python -m app.cli wearables-backfill --help)
python3 scripts/check_boundaries.py
bash scripts/check-pii.sh
```

## Docs index

- [DESIGN.md](DESIGN.md) — architecture, data model, flows, invariants, API/flags.
- [PATTERNS.md](PATTERNS.md) — module-specific implementation patterns and pitfalls.
- [AGENTS.md](AGENTS.md) — how an agent should work here.
- [docs/architecture.md](docs/architecture.md) — edge-node architecture and API contract.
- [docs/config-driven-body-analysis-design.md](docs/config-driven-body-analysis-design.md) — config-driven capture + body analytics design.
- [docs/config-driven-body-analysis-plan.md](docs/config-driven-body-analysis-plan.md) — task-by-task implementation plan.
- [docs/device-inventory.md](docs/device-inventory.md) — reference watch OS/sensor survey notes.
- [docs/input-actuator-inventory.md](docs/input-actuator-inventory.md) — input/actuator inventory and mappings.
- [docs/ppg-capability-report.md](docs/ppg-capability-report.md) — raw optical PPG capability findings.
- [docs/battery-baseline.md](docs/battery-baseline.md) — power baseline and reversible bloat guidance.

> Files under `docs/` are dated historical designs/specs/plans for this module; many retain pre-module paths (for example `app/...` or `src/lib/...`). Treat the current code, this README, and `DESIGN.md` as authoritative; use dated files for rationale, invariants, and rollout history.
