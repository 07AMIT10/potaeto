# Wearables — Agent Guide

## Read order

1. Repository root `AGENTS.md` and `docs/ARCHITECTURE.md` / `docs/PATTERNS.md`.
2. This file, then module `README.md`, `DESIGN.md`, `PATTERNS.md`.
3. Relevant backend code (`api.py`, `repo.py`, `store.py`, `processing.py`,
   `body.py`, `rollups.py`, `config.py`, `audio_notes.py`, `jobs.py`, `tools.py`)
   or watch code under `apps/wear/app/src/main/java/com/potaeto/wear/`.
4. Relocated specs in `modules/wearables/docs/` (start with
   `config-driven-body-analysis-design.md` and `architecture.md`).

## Owned paths and boundaries

- Owned: `apps/orchestrator/app/modules/wearables/`,
  `apps/orchestrator/tests/test_wearables_*.py`,
  `src/modules/wearables/`, `src/app/wearables/`, `apps/wear/`,
  `modules/wearables/`.
- Declared backend dependencies (from `module.toml`): `memory`, `notes`,
  `voice`. Import them only through their public `__init__.py` (`__all__`);
  no deep imports. Frontend has no declared module dependencies.
- Do not edit `app/main.py`, `agent/factory.py`, `src/app/page.tsx`,
  `src/app/layout.tsx`, generated catalogs/overlays, other modules, or frozen
  baseline migrations (`0001`–`0034`). Register module wiring in `module.py`;
  add new migrations under `apps/orchestrator/app/modules/wearables/migrations/`.

## Commands

```bash
python3 scripts/modules.py test wearables
python3 scripts/modules.py test wearables --backend
(cd apps/orchestrator && uv run --extra dev pytest tests/test_wearables_api.py -q)
(cd apps/orchestrator && uv run --extra dev pytest tests/test_wearables_rollups.py -q)
npx vitest run src/modules/wearables
(cd apps/wear && ./gradlew :app:testDebugUnitTest)
(cd apps/wear && ./gradlew :app:assembleDebug)
python3 scripts/modules.py check
python3 scripts/check_boundaries.py
bash scripts/check-pii.sh
```

Use `python3 scripts/modules.py test wearables` as the default verification;
run focused pytest/vitest while iterating. Do not commit APKs, raw captures,
`.env.map`, or pairing codes.

## Common recipes

- **Add or change an endpoint:** validate in `api.py` (Pydantic, headers,
  caps, rate limit), keep SQL/state transitions in `repo.py`, scope by
  `ctx.user_id`, return wire DTOs without paths/raw data, add contract tests in
  `test_wearables_api.py`. Never block on DSP; use the pending/background
  pattern.
- **Change storage or schema:** remember baseline `0025`–`0034` are frozen;
  add a module migration file, update repos/DTOs, and add upgrade tests that
  simulate legacy rows. Keep chunk/audio writes atomic and mode `0600`.
- **Change DSP/body analytics:** preserve streaming bounded-memory behavior,
  mergeable sums, and wear/quality gates. Update golden/parity tests and bump
  the algorithm/pipeline version when numbers or parameters change. Never
  invent clinical claims.
- **Add a config key:** add it to `CONFIG_SPEC` with scope/bounds/default/version,
  add any cross-field guardrail, mirror the bound in watch `WatchConfig.kt` and
  update `WatchConfigSpecTest` + repo/API tests. Keep server-scope keys server
  only and maintain legacy `set_config` parity.
- **Watch change:** keep the app standalone (no phone companion) and offline
  chunk-first. Run JVM unit tests; verify service listener/wake-lock teardown
  and upload-after-ack deletion. Reference devices generically in docs.
- **Tools:** read-only interactive tools use `as_tool_map()` gated by
  `include_wearables`; internal job tools use `as_job_tool_map()` gated by
  `include_wearables_jobs`. Cap outputs, return errors rather than raising, and
  never surface coordinates/raw series/manifests.

## Privacy and definition of done

- Treat all wearable data as private personal sensing. Never commit device
  serials, MACs, private hostnames/IPs, tokens, raw sensor payloads, or
  device-specific inventory dumps; use neutral placeholders.
- Done when: behavior matches `DESIGN.md`/`PATTERNS.md`, backend and frontend
  tests pass, `modules.py check` and boundary/PII checks pass, migrations are
  additive and tested, and `README.md`/`DESIGN.md`/`docs/` are updated for any
  API, schema, config, or algorithm change.
