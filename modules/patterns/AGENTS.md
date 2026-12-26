# Insights & Awareness — Agent Guide

Repository docs: [Architecture](../../docs/ARCHITECTURE.md) · [Patterns](../../docs/PATTERNS.md) · [Module guide](../../docs/MODULE_GUIDE.md) · [Module catalog](../../docs/MODULES.md).

## Read order

1. `modules/patterns/README.md` — surfaces, APIs, concepts.
2. `modules/patterns/DESIGN.md` — tables, detection/clustering/matching rules,
   flags, dependencies.
3. `modules/patterns/PATTERNS.md` — invariants, privacy rules, pitfalls.
4. `modules/patterns/AGENTS.md` (this file) — boundaries, recipes, commands.
5. `modules/patterns/docs/insights-awareness-design.md` and
   `modules/patterns/docs/insights-awareness-plan.md` for product intent and
   task history.
6. Code: `service.py`, `repo.py`, `detect.py`, `cluster.py`, `match.py`,
   `context.py`, `notify.py`, `tools.py`, `jobs.py`, `runtime.py`, `api.py`,
   then `src/modules/patterns/components/*` and `src/lib/core/client.ts`.

## Owned paths and declared dependencies

- Backend: `apps/orchestrator/app/modules/patterns/`; frontend:
  `src/modules/patterns/`, `src/app/patterns/`.
- Manifest/docs: `modules/patterns/module.toml`, `modules/patterns/*.md`,
  `modules/patterns/docs/`.
- Tests: `apps/orchestrator/tests/test_patterns_*.py`; co-located `*.test.tsx`
  under `src/modules/patterns/` and `src/app/patterns/`.
- Manifest deps: backend `depends_on = ["hardware", "telemetry"]`; frontend
  `frontend_depends_on = []`.

Use only public roots (`app.modules.telemetry` exports, hardware
`get_alert_manager`/bridge as imported). Read `telemetry.db`/`host.db` only via
telemetry's read-only connectors; add new cross-module imports to the
manifest/descriptor and check `scripts/check_boundaries.py`.

## Common-task recipes

- **Detector signal:** update `DEFAULT_ROOM_SPECS`/`DEFAULT_HOST_SPECS` and
  `_ROOM_METRICS`/`_HOST_METRICS` in `detect.py`, labels in `service.py`
  (`_KIND_LABELS`) and `context.py`, then `test_patterns_detect.py` and (if
  kinds change) clustering/API tests.
- **Clustering/matching:** `cluster.py`/`match.py` are pure; keep
  confidence/signature/schedule contracts and update `test_patterns_cluster.py`
  / `test_patterns_match.py`. Required signals are fail-closed and
  direction-aware.
- **API/schema change:** Pydantic models/route in `api.py`, logic in
  `service.py`, persistence in `repo.py`, then `src/lib/core/client.ts`,
  `src/lib/core/types.ts`, and frontend tests. New SQL belongs in
  `apps/orchestrator/app/modules/patterns/migrations/NNNN_description.sql`
  (existing tables are frozen baseline `0022`/`0024`).
- **Notifications/corrections:** keep claim-before-send
  (`_claim_notification`), transactional message+sync+`notified_at`, and all
  gates (recency, score/quality/confidence, quiet hours, per-pattern/day and
  global caps). Test with a recording notifier and fixed `now_ms`.
- **Context/tools/UI:** `context.py` stays read-only and exception-free; tools
  are contributed only when telemetry/host paths exist; prompt injection is
  gated by `awareness_enabled`. Keep `src/app/patterns/page.tsx` thin; handle
  config unavailable/disabled states, offline cache, and accessible controls.

## Commands and tests

```bash
python3 scripts/modules.py test patterns
python3 scripts/modules.py test patterns --backend   # or --frontend
cd apps/orchestrator && uv run --extra dev pytest \
  tests/test_patterns_api.py tests/test_patterns_detect.py \
  tests/test_patterns_cluster.py tests/test_patterns_match.py \
  tests/test_patterns_e2e.py -q
npx vitest run src/modules/patterns/components/PatternsPage.test.tsx \
  src/app/patterns/nav.test.tsx
```

## What not to touch

- Do not write to `telemetry.db`/`host.db` or change their schemas from here;
  coordinate via `modules/telemetry`.
- Do not edit other modules' tables, frozen baseline migrations, generated
  catalog files, or kernel prompt/tool allowlists unless the task owns them.
- Do not add LLM/network calls to detection, clustering, matching, or naming;
  do not return raw telemetry rows from APIs or persist raw host/room detail in
  `patterns`/`episodes`.
- Do not put real home telemetry, personal names, hostnames, private paths, or
  credentials in fixtures, docs, or commits.

## Definition of done

- Focused backend/frontend tests pass; new rules have tests at the right layer
  (pure algorithm, service/repo, API, or e2e).
- Detection stays idempotent and user-owned state survives reruns; no
  notification bypasses claim/gates; catalogue works without telemetry paths.
- `python3 scripts/modules.py validate` and
  `python3 scripts/check_boundaries.py` pass; manifest/docs updated; no PII.
