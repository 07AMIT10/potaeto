# Polestar

Polestar is the user's life-goals layer: goals with a why, horizon, target
date, weighted milestones, and a progress ledger. Progress percentage is
derived from milestone completion, never edited directly. Potaeto captures
updates conversationally through agent tools; the `/polestar` UI is for review
(Goals, Plan, Journey) and editing.

## Owned surfaces

| Surface | Paths |
|---|---|
| Backend | `apps/orchestrator/app/modules/polestar/` (`api.py`, `repo.py`, `tools.py`, `module.py`) |
| Backend tests | `apps/orchestrator/tests/test_polestar_*.py` |
| Frontend | `src/modules/polestar/` (`lib/`, `components/`), `src/app/polestar/` |
| Docs | `modules/polestar/` |

The descriptor (`order = 30`) mounts `/v1/polestar` and contributes
`PolestarTools`. There is no feature flag, startup hook, or background worker.

## Backend API

Public root `app/modules/polestar/__init__.py` exports `Goal`, `GoalDetail`,
`GoalRepo`, `GoalSummary`, `Milestone`, `MilestoneRepo`, `PolestarTools`,
`ProgressEvent`, `ProgressRepo`, `Timeline`. Repositories are the only writers
of `goals`, `milestones`, and `progress_events`; every method is user-scoped.

Endpoints under `/v1/polestar` (all device-authenticated via `require_device`;
foreign or missing ids return 404):

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/goals` | List goals with derived summary (`status`, `horizon`, `include_achieved`, `limit` ≤ 500, `offset`) |
| `POST` | `/goals` | Create a goal (201) |
| `GET` | `/goals/{goal_id}` | Goal detail: goal, milestones, recent 20 events, summary |
| `PATCH` | `/goals/{goal_id}` | Patch supplied fields |
| `DELETE` | `/goals/{goal_id}` | Soft delete (204) |
| `POST` | `/goals/{goal_id}/milestones` | Add a weighted milestone (201) |
| `PATCH` | `/milestones/{milestone_id}` | Patch title/due date/weight/status |
| `POST` | `/milestones/{milestone_id}/complete` | Mark done (idempotent) |
| `DELETE` | `/milestones/{milestone_id}` | Soft delete (204) |
| `POST` | `/goals/{goal_id}/progress` | Append a progress event (201) |
| `GET` | `/goals/{goal_id}/progress` | List events newest first (`limit` ≤ 200) |
| `DELETE` | `/progress/{event_id}` | Hard delete one owned event (204) |
| `GET` | `/timeline` | Goals + milestones + latest 100 events for Plan/Journey |
| `GET` | `/summary` | Compact North Star payload (active count, due in 7d, events in 7d, top 3 active goals) |

Wire rows are snake_case; the frontend normalizes them to camelCase.

## Agent tools

`PolestarTools(conn).as_tool_map()` exposes eight tools (the loop injects
`user_id`): `goal_create`, `goal_list`, `goal_get`, `goal_update`,
`milestone_add`, `milestone_complete`, `progress_log`, `goal_summary`.
Failures return `{"ok": false, "error": "not_found"|"invalid_argument",
"message": ...}`. `why` is capped at 1,000 chars and progress `note` at 500
chars in tool payloads. The kernel appends `POLESTAR_INSTRUCTION` from
`app/agent/prompts.py` only when `goal_create` is registered.

## Frontend

There is no frontend public barrel for Polestar; its routes and components are
consumed only by its own `src/app/polestar/` pages. It declares
`frontend_depends_on = ["notes"]` and imports `NotesApi`/`Note` from
`@/modules/notes`.

- `lib/api.ts` — `PolestarApi` (`listGoals`, `createGoal`, `getGoal`,
  `updateGoal`, `deleteGoal`, `addMilestone`, `updateMilestone`,
  `completeMilestone`, `deleteMilestone`, `logProgress`, `listProgress`,
  `deleteProgress`, `getTimeline`, `getSummary`) and wire normalizers.
- `lib/types.ts` / `lib/format.ts` — camelCase domain types and display helpers.
- `components/` — `GoalCard`, `GoalComposer`, `ProgressComposer`,
  `PlanTimeline`, `JourneyTimeline`, `NorthStarCard`, and `RelatedNotes`.
- `src/app/polestar/page.tsx` — static `/polestar` page with Goals, Plan, and
  Journey tabs; `src/app/polestar/goal/page.tsx` — goal detail at
  `/polestar/goal?id=...` (`useSearchParams` inside `Suspense`), loading
  goal detail and read-only related notes anchored with `anchor_type='goal'`.

## Tests and commands

```bash
python3 scripts/modules.py test polestar
python3 scripts/modules.py test polestar --backend
python3 scripts/modules.py test polestar --frontend

(cd apps/orchestrator && uv run --extra dev pytest -q tests/test_polestar_*.py)
npx vitest run src/modules/polestar
python3 scripts/modules.py check
python3 scripts/check_boundaries.py
bash scripts/check-pii.sh
```

## Docs index

- [DESIGN.md](DESIGN.md) — data model, derived metrics, flows, invariants.
- [PATTERNS.md](PATTERNS.md) — repository/tool/UI patterns and pitfalls.
- [AGENTS.md](AGENTS.md) — working rules and recipes for agents.
- [docs/polestar-design.md](docs/polestar-design.md) — v1 design.
- [docs/polestar-plan.md](docs/polestar-plan.md) — implementation plan.
- [Repository architecture](../../docs/ARCHITECTURE.md) and
  [shared patterns](../../docs/PATTERNS.md).

> Files under `docs/` are dated historical designs/specs/plans for this module; many retain pre-module paths (for example `app/...` or `src/lib/...`). Treat the current code, this README, and `DESIGN.md` as authoritative; use dated files for rationale, invariants, and rollout history.
