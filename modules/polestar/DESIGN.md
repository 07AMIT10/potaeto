# Polestar — Design

## Purpose

Polestar holds a small set of life goals, each with a why, horizon, target
date, and ladder of weighted milestones. Progress is derived from the ledger
and milestone completion rather than typed as a percentage: `progress_pct` is
the weighted share of done milestones; `progress_events` record what actually
happened in the user's words for the Journey view.

## Architecture

```
/v1/polestar (api.py) ──┐
PolestarTools (tools.py)┼─> GoalRepo / MilestoneRepo / ProgressRepo (repo.py)
Frontend PolestarApi ───┘        └─> SQLite goals, milestones, progress_events
```

- `module.py` registers the router and `PolestarTools` (`order = 30`, no
  backend dependencies, no lifecycle hooks).
- `api.py` exposes Pydantic v2 request/response models; repository
  `LookupError` maps to 404 and `ValueError` to 400.
- `repo.py` validates text caps, enums, `YYYY-MM-DD` dates, and weights before
  writing; all queries require `user_id`.
- Frontend `PolestarApi` wraps `CoreClient.fetch`, normalizing snake_case wire
  rows to camelCase types. The goal detail page reads related notes through
  `NotesApi` (`anchorType: 'goal'`, `anchorId: goalId`).

## Data model

Tables owned: `goals`, `milestones`, `progress_events`, defined in the frozen
baseline migration `apps/orchestrator/app/db/migrations/0016_polestar.sql`.
The module currently has no `migrations/` directory; new schema changes belong
in `apps/orchestrator/app/modules/polestar/migrations/NNNN_*.sql`.

- **goals**: `id` (`goal` prefix), `user_id`, `title`, `why`, `horizon`,
  `status`, `start_date`, `target_date`, `achieved_at`, `parent_id`
  (self-FK, optional, same user), `color`, `icon`, `created_at`, `updated_at`,
  `deleted_at`.
- **milestones**: `id` (`ms` prefix), `goal_id`, `user_id`, `title`,
  `due_date`, `status`, `weight` (REAL default 1.0), `completed_at`,
  `created_at`, `updated_at`, `deleted_at`.
- **progress_events**: `id` (`pev` prefix), `goal_id`, `user_id`,
  `milestone_id` (nullable, must belong to the goal), `occurred_on`, `delta`
  (REAL default 1.0), `metric`, `note`, `note_id` (nullable pointer, no FK),
  `source`, `created_at`. Events are hard-deleted by the owner.

Enumerations:
- horizon: `life | 10y | 5y | 3y | 1y | quarter | custom`
- goal status: `active | paused | achieved | abandoned`
- milestone status: `pending | done | missed | cancelled`
- progress source: `voice | chat | manual | derived`

Caps: title 300, why 4,000, progress note 4,000, color/icon 20, metric 40,
milestone weight `> 0` and `≤ 1,000`, goal list limit 500, progress list limit
200. Dates are validated as `YYYY-MM-DD`; timestamps are UTC ISO-8601 text.

## Flows and invariants

1. **Goal lifecycle.** Creating a goal sets `status='active'`, `start_date` to
   today when omitted, and `achieved_at=NULL`. Updating to `status='achieved'`
   sets `achieved_at` once; moving to any other status clears it. Deleting a
   goal is soft; repeating is a no-op.
2. **Parent goals.** `parent_id` must reference a non-deleted goal owned by
   the same user and cannot be the goal itself. List/detail only see the
   user's goals.
3. **Listing semantics.** `list_goals` excludes deleted rows and orders by
   `target_date IS NULL, target_date ASC, created_at DESC, id DESC`. With no
   explicit `status`, achieved/abandoned goals are hidden unless
   `include_achieved=True`; `status='all'` includes every non-deleted status.
4. **Milestones.** Milestones belong to an owned goal. `complete_milestone`
   is idempotent and preserves the first `completed_at`; updating status to
   `done` sets `completed_at` if absent, any other status clears it. Deleting
   is soft.
5. **Progress percentage.** Weighted completion over non-deleted milestones:
   `sum(weight where status='done') / sum(weight) * 100`, or `0.0` when there
   are no milestones. `progress_events.delta` and `metric` describe the
   Journey and never change `progress_pct`.
6. **Summary numbers.** `GoalSummary` carries `progress_pct`,
   `milestone_total`, `milestone_done`, `event_count`, `last_event_on`,
   `days_remaining` (UTC date difference; negative means overdue), and
   `next_milestone` (earliest pending; undated last). `GET /summary` returns
   total active goals, pending milestones due in the next 7 days, events since
   seven days ago, and summaries for the first three active goals.
7. **Timeline.** `/timeline` composes goal summaries, all their non-deleted
   milestones, and up to the latest 100 events for Plan and Journey.
8. **Progress events.** `log_progress` requires a non-blank note, defaults
   `occurred_on` to today, validates source and finite delta, and verifies a
   supplied `milestone_id` belongs to the same goal and user. Events are listed
   newest first by `occurred_on` and hard-deleted on request.

## API contract summary

`/v1/polestar`, every route device-authenticated and scoped to
`AuthContext.user_id`. Validation failures from Pydantic return 422; repository
`ValueError` returns 400; missing/foreign ids return 404. Responses:
`GoalResponse`, `GoalSummaryResponse`, `GoalListResponse`,
`GoalDetailResponse`, `MilestoneResponse`, `ProgressResponse`,
`ProgressListResponse`, `TimelineResponse`, `PolestarSummaryResponse`. The
frontend expects snake_case wire fields and normalizes them in
`src/modules/polestar/lib/api.ts`.

## Tools contract

`PolestarTools` wraps the repositories with eight tools:
`goal_create`, `goal_list`, `goal_get`, `goal_update`, `milestone_add`,
`milestone_complete`, `progress_log`, `goal_summary`. Errors return
`{"ok": false, "error": ..., "message": ...}`; payloads cap `why` at 1,000 and
progress `note` at 500 chars. `POLESTAR_INSTRUCTION` in
`app/agent/prompts.py` is appended only when `goal_create` is registered and
requires confirmation before creating a goal and using the user's own words for
progress.

## Flags, dependencies, sidecars

- No feature flag or kill switch; router and tools are always registered.
- Backend `depends_on = []`; frontend `frontend_depends_on = ["notes"]` for the
  read-only Related notes list on the goal detail page.
- No external sidecars, background jobs, reminders, or notification workers.
- Historical specs in `docs/` predate the module move: they cite
  `app/api/polestar.py`, `app/db/repositories/goals.py`, and
  `app/tools/polestar.py`; those now live under
  `apps/orchestrator/app/modules/polestar/`. The original v1 non-goal of
  cross-linking notes has since been implemented client-side via note anchors
  (`anchor_type='goal'`).
