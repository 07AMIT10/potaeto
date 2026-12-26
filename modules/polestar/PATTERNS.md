# Polestar — Patterns

## Repository and user-isolation rules

- Every `GoalRepo`, `MilestoneRepo`, and `ProgressRepo` method takes `user_id`
  and scopes `WHERE user_id = ?`; there is no id-only lookup. Foreign ids raise
  `LookupError` and become 404 at the API (never 403).
- Never log goal titles, `why` text, progress notes, or tool payloads. Audit
  lines may reference ids only.
- Validate before SQL in the repository (`_text`, `_optional_text`,
  `_validate_choice`, `_validate_date`, `_weight`); API and tools then share
  the same caps and enum checks. API Pydantic literals and repository tuples
  are asserted equal at import time in `api.py`.
- Writes use `BaseRepo.write_transaction()`. Soft-delete goals and milestones
  (`deleted_at`); hard-delete progress events.

## Domain invariants to preserve

- `progress_pct` comes only from weighted milestone completion, 0 when there
  are no milestones; `delta` and `metric` on progress events never change it.
- `complete_milestone` is idempotent and keeps the first `completed_at`.
- `achieved_at` is set when status becomes `achieved` and cleared when moving
  away; never let it drift from `status`.
- `list_goals` hides achieved/abandoned by default unless an explicit status or
  `include_achieved=True` is given. Ordering puts undated goals last.
- `parent_id` must belong to the same user and cannot self-reference.
- `milestone_id` on a progress event must belong to that goal and user.
- Date fields are strict `YYYY-MM-DD`; `days_remaining` is computed against UTC
  today and may be negative for overdue goals.
- `timeline` returns at most the latest 100 events but all milestones of the
  listed goals; keep the Plan/Journey payload bounded.

## API and frontend pitfalls

- `update_goal` and `update_milestone` treat `None` as "field omitted"; PATCH
  cannot currently clear nullable fields (`target_date`, `parent_id`,
  `due_date`, `color`, `icon`) with JSON `null`. Do not build UI that assumes
  null clears a field; add explicit clearing semantics and tests first.
- `GoalUpdateRequest`/`MilestoneUpdateRequest` send `model_dump()` including
  `None`; the repo's `is not None` checks are what make PATCH partial.
- `PolestarApi.getGoal` merges the detail `summary` block with the `goal` row
  when normalizing; keep both shapes in sync with `GoalDetailResponse`.
- The goal detail route is `/polestar/goal?id=...` (static export, no dynamic
  segment). `useSearchParams()` must stay inside `Suspense`.
- Related notes are read-only here: use `NotesApi.list({anchorType: 'goal',
  anchorId, status: 'all', limit: 20})`, never edit/confirm notes from
  Polestar. Import from `@/modules/notes` only (declared
  `frontend_depends_on = ["notes"]`).
- `RelatedNotes` failure is swallowed to an empty list so a notes outage does
  not break goal detail; keep that isolation best-effort.

## Agent tool conventions

- Tools return `{"ok": false, "error": "not_found"|"invalid_argument",
  "message": ...}` instead of raising; a model can recover from a bad id.
- Payloads stay compact: `why` 1,000 chars, progress `note` 500 chars,
  milestone pointers include id/title/due_date/status only.
- `goal_create` defaults to `horizon="1y"`, `why=""`; tools rely on
  `POLESTAR_INSTRUCTION` (kernel `app/agent/prompts.py`) to require user
  confirmation before creating a goal and verbatim progress notes.
- `goal_summary` with an id returns the summary plus the last five events; with
  no id returns summaries for every active goal.

## Testing patterns

- Backend: `test_polestar_repo.py` (validation, weighting, parent rules,
  isolation, idempotency), `test_polestar_api.py` (routes, 404/400, filters),
  `test_polestar_tools.py` (envelopes, caps, foreign ids),
  `test_polestar_prompt.py` (prompt only appears with `goal_create`).
- Frontend: Vitest + Testing Library tests for `lib/api.ts` normalizers and
  each component (`GoalCard`, `GoalComposer`, `ProgressComposer`,
  `PlanTimeline`, `JourneyTimeline`, `NorthStarCard`, `RelatedNotes`); mock
  `PolestarApi`/`useCore` and wait on UI state rather than fixed delays.
- Two-user isolation belongs in repo and API tests for any new query.
