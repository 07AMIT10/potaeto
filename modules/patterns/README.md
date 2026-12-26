# Insights & Awareness

Repository docs: [Architecture](../../docs/ARCHITECTURE.md) · [Patterns](../../docs/PATTERNS.md) · [Module guide](../../docs/MODULE_GUIDE.md) · [Module catalog](../../docs/MODULES.md).

Deterministic telemetry pattern detection and awareness layer for Potaeto:
finds recurring shapes ("episodes") in room and host telemetry, clusters them
into candidate patterns the user can name, matches new occurrences of named
patterns, sends bounded proactive chat notes, and exposes awareness context to
the agent and the `/patterns` page.

## What this module owns

- Episode detection over `telemetry_1m` (room) and raw `host_samples`
  (system) with baselines, hysteresis, gap handling, and quality scoring.
- Candidate clustering and signature/schedule extraction; the `patterns` and
  `episodes` tables in the app database.
- Pattern lifecycle and correction feedback (name, rename, pause, resume,
  ignore, merge, delete, confirm/reject occurrence, confidence updates).
- Matching named patterns and delivering bounded proactive chat notes into
  the messages/sync tables (`channel="proactive"`).
- Compact awareness context for the agent prompt and `awareness_context` tool,
  a daily episode-retention prune, and the two scheduled awareness jobs.
- The Patterns UI and its offline-cached catalogue.

## Surfaces and owned paths

- Backend: `apps/orchestrator/app/modules/patterns/` (`detect.py`,
  `cluster.py`, `match.py`, `repo.py`, `service.py`, `context.py`,
  `notify.py`, `tools.py`, `jobs.py`, `runtime.py`, `api.py`, `common.py`,
  `module.py`); frontend: `src/modules/patterns/`, route
  `src/app/patterns/page.tsx` (plus `nav.test.tsx`).
- Manifest: `modules/patterns/module.toml` (`order = 80`,
  `depends_on = ["hardware", "telemetry"]`, `frontend_depends_on = []`; UI
  `href = "/patterns"`, home nav "Patterns").
- Docs/tests: `modules/patterns/` and `modules/patterns/docs/`;
  `apps/orchestrator/tests/test_patterns_*.py`; co-located frontend tests.

## Public API and types

### HTTP (all require `require_device`)

- `GET /v1/patterns?status=&scope=`, `GET /v1/patterns/candidates`,
  `GET /v1/patterns/{id}` (pattern + recent occurrences + `what_else_changed`).
- `POST /v1/patterns/{id}/name` `{name, notes?}`; `PATCH /v1/patterns/{id}`
  (`name`, `status`, `notes`); `POST /v1/patterns/{id}/merge` `{other_id}`;
  `DELETE /v1/patterns/{id}` (removes pattern + episodes).
- `POST /v1/patterns/{id}/occurrences/{episode_id}/feedback`
  `{verdict: "confirmed" | "rejected"}`; `GET /v1/episodes?since=&limit=`
  (limit 1–100).
- `GET /v1/awareness/config` — non-sensitive capabilities (`enabled`,
  `timezone`, note policy, `telemetry_source`, `patterns_available`,
  `version`).
- `GET /v1/awareness/context?window=24h` — room/host/episodes/patterns/alerts
  snapshot (`window` accepts `\d+h` or `\d+d`, clamped to 720h).
- `POST /v1/awareness/run` — detect + match + notify now; additionally requires
  `require_admin`; 409 when busy, 503 when telemetry stores are unavailable.

Response models (`PatternInfo`, `EpisodeInfo`, `WhatElseChanged`,
`PatternDetail`, `AwarenessContext`, `AwarenessConfig`, `RunDetectionResponse`)
never include raw telemetry rows.

### Agent tools (`PatternTools.as_tool_map`)

`pattern_name`, `awareness_context`, `patterns_detect`, `patterns_daily`.
Tools are contributed only when `ModuleToolContext` supplies at least one
telemetry/host store path; the kernel passes paths only when
`POTAETO_AWARENESS_ENABLED=1`.

### Python public root (`app.modules.patterns`)

`PatternService`, `PatternRepo`, `EpisodeRepo`, `PatternTools`,
`build_awareness_context`, `build_prompt_summary`, `ensure_pattern_jobs`,
`disable_pattern_jobs`. `Pattern`/`Episode` dataclasses live in `repo.py`;
`PatternService` raises `DetectionBusy` / `DetectionUnavailable`.

### Frontend API

`CoreClient` methods: `listPatterns`, `getCandidates`, `getPattern`,
`namePattern`, `updatePattern`, `mergePatterns`, `deletePattern`,
`recordPatternFeedback`, `getEpisodes`, `getAwarenessContext`,
`getAwarenessConfig`. Types (`src/lib/core/types.ts`): `PatternInfo`,
`PatternCandidate`, `EpisodeInfo`, `WhatElseChanged`, `PatternDetail`,
`AwarenessContext`, `AwarenessConfig`. Components: `PatternsPageContent`
(filters, cached snapshot, offline/error/feature states), `CandidateCard`,
`PatternCard`, `PatternDetail` drawer, `EpisodeRow`, `PatternSparkline`.

## Key concepts

- **Episodes** are detected change-points with `signals_json` (before/during
  delta, timing, coverage) and `evidence_json`; status
  `detected`/`confirmed`/`rejected`, plus `ended`/`truncated`/`score`/`quality`.
- **Patterns** are recurring shapes with `signature_json` (one or more
  variants) and `schedule_json`; statuses are `candidate`, `named`, `paused`,
  `ignored`, `merged`. Only `named` patterns are matched or notified.
- **Confidence is user-earned:** naming starts at 0.5; confirm `+0.1`, reject
  `-0.1` (clamped 0–1); below 0.35 a named pattern pauses.
- **Data quality gates:** low-quality episodes are excluded from clustering and
  notifications; open/truncated runs stay visible but never count or notify.
- **Local-only, deterministic:** no LLM in detection/clustering/matching/naming;
  times are UTC epoch ms, interpreted in `POTAETO_USER_TZ`.

## Commands and tests

```bash
python3 scripts/modules.py test patterns
python3 scripts/modules.py test patterns --backend
python3 scripts/modules.py test patterns --frontend

cd apps/orchestrator && uv run --extra dev pytest tests/test_patterns_api.py -q
cd apps/orchestrator && uv run --extra dev pytest tests/test_patterns_e2e.py -q
npx vitest run src/modules/patterns/components/PatternsPage.test.tsx
```

## Docs

- [DESIGN.md](DESIGN.md) — architecture, tables/migrations, detection,
  clustering, matching/notifications, API contract, flags/dependencies.
- [PATTERNS.md](PATTERNS.md) — invariants, privacy/security rules, testing
  patterns, pitfalls.
- [AGENTS.md](AGENTS.md) — read order, owned paths, recipes, commands, boundaries.
- [docs/insights-awareness-design.md](docs/insights-awareness-design.md) — overall
  Insights awareness and telemetry design (approved 2026-12-01).
- [docs/insights-awareness-plan.md](docs/insights-awareness-plan.md) —
  task-by-task implementation plan and test mapping.

> Files under `docs/` are dated historical designs/specs/plans for this module; many retain pre-module paths (for example `app/...` or `src/lib/...`). Treat the current code, this README, and `DESIGN.md` as authoritative; use dated files for rationale, invariants, and rollout history.
