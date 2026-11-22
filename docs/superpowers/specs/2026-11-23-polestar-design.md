# Polestar v1 — Design

**Branch:** `feat/polestar`
**Product:** Potaeto

## Intent

Polestar is the user's life-goals layer. It holds a small number of goals, each
with a *why*, a horizon, a target date, and a ladder of milestones. Progress is
not a number the user edits; it is a ledger of progress events plus weighted
milestone completion, from which the UI and Potaeto derive a percentage.

Potaeto is the input surface. The UI is for review: a Plan timeline (goals and
milestones into the future) and a Journey timeline (what actually happened).

## Non-goals (v1)

- Habits, streaks, daily quotas, gamification.
- Reminders/notifications and the proactive weekly review job (v1.1).
- Cross-linking to Notes (the integration step wires `anchor_type='goal'`).
- Reading/audiobook-derived progress.
- Drag-and-drop Gantt charts, recurring goals, shared goals, multi-user.
- Editing shared navigation (`ChatUI.tsx`, `src/app/page.tsx`). The controller
  wires navigation at integration time.

## Global constraints

- Python 3.11+ style: `from __future__ import annotations`, dataclasses,
  FastAPI + Pydantic v2, SQLite repos via `BaseRepo`, Google-style docstrings.
- Every repository method takes `user_id` as a required argument and scopes
  every query with `WHERE user_id = ?`. No "get by id only" method.
- Every HTTP route uses `require_device` / `AuthContext` / `get_db` exactly like
  `app/api/memory.py`.
- IDs: `new_id("goal")`, `new_id("ms")`, `new_id("pev")`.
- Timestamps: UTC ISO-8601 text; dates are `YYYY-MM-DD`.
- Do not log goal titles, `why` text, or progress text. Audit rows may reference
  ids only.
- PII/OSS rule: no personal names, emails, hostnames, or absolute home paths in
  code, tests, docs, fixtures, or commit messages. Use neutral placeholders.

## Data model — `app/db/migrations/0015_polestar.sql`

Additive, `CREATE TABLE IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS` only.

```sql
CREATE TABLE IF NOT EXISTS goals (
    id             TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL REFERENCES users(id),
    title          TEXT NOT NULL,
    why            TEXT NOT NULL DEFAULT '',
    horizon        TEXT NOT NULL DEFAULT '1y'
                   CHECK (horizon IN ('life','10y','5y','3y','1y','quarter','custom')),
    status         TEXT NOT NULL DEFAULT 'active'
                   CHECK (status IN ('active','paused','achieved','abandoned')),
    start_date     TEXT,
    target_date    TEXT,
    achieved_at    TEXT,
    parent_id      TEXT REFERENCES goals(id) ON DELETE SET NULL,
    color          TEXT,
    icon           TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    deleted_at     TEXT
);

CREATE TABLE IF NOT EXISTS milestones (
    id             TEXT PRIMARY KEY,
    goal_id        TEXT NOT NULL REFERENCES goals(id) ON DELETE CASCADE,
    user_id        TEXT NOT NULL REFERENCES users(id),
    title          TEXT NOT NULL,
    due_date       TEXT,
    status         TEXT NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending','done','missed','cancelled')),
    weight         REAL NOT NULL DEFAULT 1.0,
    completed_at   TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    deleted_at     TEXT
);

CREATE TABLE IF NOT EXISTS progress_events (
    id             TEXT PRIMARY KEY,
    goal_id        TEXT NOT NULL REFERENCES goals(id) ON DELETE CASCADE,
    user_id        TEXT NOT NULL REFERENCES users(id),
    milestone_id   TEXT REFERENCES milestones(id) ON DELETE SET NULL,
    occurred_on    TEXT NOT NULL,
    delta          REAL NOT NULL DEFAULT 1.0,
    metric         TEXT,
    note           TEXT NOT NULL DEFAULT '',
    note_id        TEXT,
    source         TEXT NOT NULL DEFAULT 'manual'
                   CHECK (source IN ('voice','chat','manual','derived')),
    created_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_goals_user_status
    ON goals(user_id, deleted_at, status, target_date);
CREATE INDEX IF NOT EXISTS idx_goals_user_parent
    ON goals(user_id, parent_id);
CREATE INDEX IF NOT EXISTS idx_milestones_goal
    ON milestones(goal_id, deleted_at, status, due_date);
CREATE INDEX IF NOT EXISTS idx_milestones_user
    ON milestones(user_id, deleted_at, due_date);
CREATE INDEX IF NOT EXISTS idx_progress_goal
    ON progress_events(goal_id, occurred_on DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_progress_user
    ON progress_events(user_id, occurred_on DESC, id DESC);
```

`delta`/`metric` describe the Journey; they do not change the
milestone-derived percentage. `note_id` is a nullable pointer for the later
Notes integration; no foreign key.

## Repository — `app/db/repositories/goals.py`

Dataclasses `Goal`, `Milestone`, `ProgressEvent`, `GoalDetail`, `GoalSummary`,
`Timeline`. `GoalRepo(BaseRepo)`, `MilestoneRepo(BaseRepo)`, and
`ProgressRepo(BaseRepo)` live in the same module.

Goal methods (all user-scoped):

- `create_goal(user_id, *, title, why="", horizon="1y", target_date=None,
  start_date=None, parent_id=None, color=None, icon=None) -> Goal`
  - Reject empty title; caps: title 300, why 4000, color 20, icon 20.
  - Validate horizon; default `1y`. Default `start_date` = today.
  - `parent_id` must belong to the same user if supplied.
- `get_goal(user_id, goal_id) -> Goal` — `LookupError` if absent/deleted/foreign.
- `list_goals(user_id, *, status=None, horizon=None, include_achieved=False,
  limit=100, offset=0) -> list[Goal]`
  - Excludes deleted. `status='all'`/None includes all non-deleted;
    `include_achieved=False` excludes achieved/abandoned unless a specific
    status is requested. Order `target_date IS NULL, target_date ASC,
    created_at DESC`.
- `update_goal(...)` — patches supplied fields; setting `status='achieved'`
  sets `achieved_at` if null, moving away clears it; bumps `updated_at`.
- `delete_goal(user_id, goal_id) -> None` — soft delete; idempotent.
- `progress_pct(...)` — weighted completion over non-deleted milestones; 0.0
  when none.
- `next_milestone(...)` — earliest pending by due date (NULL last), then
  `created_at`.
- `summary(...)` — progress, milestone counts, event count, last event date,
  days remaining, next milestone.
- `detail(...)` — goal + ordered milestones + last 20 events + summary.
- `timeline(user_id, *, include_achieved=False) -> Timeline`.

Milestone methods: `add_milestone`, `get_milestone`, `update_milestone`,
`complete_milestone` (idempotent), `delete_milestone` (soft).

Progress methods: `log_progress` (note required, date defaults today, source
validated, milestone must match goal/user), `list_progress` (newest first, cap
200), `delete_progress` (hard delete).

Writes use `write_transaction`. Dates validate as `YYYY-MM-DD` and raise
`ValueError` on malformed input.

## API — `app/api/polestar.py`

`router = APIRouter(prefix="/v1/polestar", tags=["polestar"])`, registered in
`app/main.py` next to the memory router. Pydantic v2 models.

- Goals: `GET /goals`, `POST /goals`, `GET /goals/{goal_id}`,
  `PATCH /goals/{goal_id}`, `DELETE /goals/{goal_id}`.
- Milestones: `POST /goals/{goal_id}/milestones`,
  `PATCH /milestones/{milestone_id}`,
  `POST /milestones/{milestone_id}/complete`,
  `DELETE /milestones/{milestone_id}`.
- Progress: `POST /goals/{goal_id}/progress`,
  `GET /goals/{goal_id}/progress`, `DELETE /progress/{event_id}`.
- Timeline/summary: `GET /timeline`, `GET /summary`.

Every route uses `ctx.user_id`, never a body-supplied user id. Invalid enum or
date → 422/400. Foreign ids → 404 (not 403).

## Agent tools — `app/tools/polestar.py`

`PolestarTools(conn)` with `as_tool_map()`, registered in
`app/agent/factory.py` with `**PolestarTools(db).as_tool_map()`.

Tools (the loop injects and hides `user_id`): `goal_create`, `goal_list`,
`goal_get`, `goal_update`, `milestone_add`, `milestone_complete`,
`progress_log`, `goal_summary`. Errors return
`{"ok": False, "error": "not_found"|"invalid_argument", "message": ...}`
rather than raising. Never expose another user's rows.

## Prompt — `app/agent/prompts.py`

`POLESTAR_INSTRUCTION` is included in `build_system_prompt` only when
`goal_create` is registered. It tells the model to:

- use the polestar tools and never invent an id, milestone, or date;
- propose a new goal in one sentence and create it only after confirmation,
  asking one clarifying question when vague;
- log progress in the user's own words and never inflate percentages;
- call `goal_summary` and speak plainly without moralizing;
- keep voice replies to two or three short spoken sentences.

## Frontend

New modules under `src/lib/polestar/` and `src/components/polestar/`:

- camelCase `Goal`, `Milestone`, `ProgressEvent`, `GoalSummary`, `GoalDetail`,
  `Timeline`, `PolestarSummary` types.
- `PolestarApi` built on `CoreClient` (mirroring `src/lib/library/api.ts`).
- `GoalCard`, `GoalComposer`, `ProgressComposer`, `PlanTimeline`,
  `JourneyTimeline`, `NorthStarCard`.
- `src/app/polestar/page.tsx`: `'use client'`, `CoreProvider`, `useCore`, pair
  prompt, Goals/Plan/Journey tabs, header "Potaeto / Polestar" and `/chat`
  link, "New goal" button.
- `src/app/polestar/goal/page.tsx`: goal detail through
  `/polestar/goal?id=...` with `useSearchParams()` inside `<Suspense>` (static
  export; no dynamic segments). The "Related notes" placeholder renders
  nothing in v1.
- Tests mock the API; no network. Tailwind tokens and `max-w-5xl`, mobile
  first.

`ChatUI.tsx`, `src/app/page.tsx`, `src/lib/core/client.ts`, and
`src/lib/core/types.ts` are untouched; the controller wires navigation.

## Acceptance criteria

1. Create a goal with title/why/horizon/target date; list it; open detail.
2. Add three milestones with weights; complete two; progress is
   `sum(done weights)/sum(weights)*100`.
3. Log progress with a note; it appears in the Journey timeline and the goal
   detail; deleting it removes it.
4. `GET /v1/polestar/timeline` returns goals, milestones, and events; the Plan
   tab renders them in date order with a today marker.
5. `goal_summary` returns progress, next milestone, and days remaining/overdue.
6. User A cannot see user B's goals, milestones, or events.
7. The prompt tells the model to confirm a new goal before creating it and not
   to inflate progress.
8. All new backend tests pass, `npx tsc --noEmit` is clean, targeted Vitest
   passes, full `npm run build` succeeds, and `scripts/check-pii.sh` is clean.
