# Polestar v1 — Implementation Plan

Date: 2026-11-23
Branch: `feat/polestar`

## Tasks executed

1. **Schema.** Added `apps/orchestrator/app/db/migrations/0016_polestar.sql`
   with `goals`, `milestones`, `progress_events`, their CHECK constraints, and
   indexes. Additive only.
2. **Repository.** Added `apps/orchestrator/app/db/repositories/goals.py`:
   `Goal`, `Milestone`, `ProgressEvent`, `GoalSummary`, `GoalDetail`,
   `Timeline`; `GoalRepo`, `MilestoneRepo`, `ProgressRepo`. Every method takes
   `user_id`; writes use `write_transaction`; dates and enums validate.
3. **API.** Added `apps/orchestrator/app/api/polestar.py` with goals,
   milestones, progress, timeline, and summary routes. Wired the router into
   `app/main.py`.
4. **Agent tools.** Added `apps/orchestrator/app/tools/polestar.py` with the
   eight tools and `{"ok": False, ...}` error payloads. Registered
   `PolestarTools(db).as_tool_map()` in `app/agent/factory.py`.
5. **Prompt.** Added `POLESTAR_INSTRUCTION` to `app/agent/prompts.py` and
   gated it on `goal_create` in `build_system_prompt`.
6. **Backend tests.** Added `tests/test_polestar_repo.py`,
   `tests/test_polestar_api.py`, `tests/test_polestar_tools.py`, and
   `tests/test_polestar_prompt.py` covering CRUD, weighted progress, the
   ledger, timelines, summaries, tools, the prompt, and user isolation.
7. **Frontend types/API.** Added `src/lib/polestar/types.ts`,
   `src/lib/polestar/format.ts`, and `src/lib/polestar/api.ts` (a `PolestarApi`
   over `CoreClient` with snake_case → camelCase normalization).
8. **Frontend components.** Added `GoalCard`, `GoalComposer`,
   `ProgressComposer`, `PlanTimeline`, `JourneyTimeline`, and `NorthStarCard`
   under `src/components/polestar/`.
9. **Pages.** Added `src/app/polestar/page.tsx` (Goals/Plan/Journey tabs,
   pair prompt, composers) and `src/app/polestar/goal/page.tsx` (detail via
   `/polestar/goal?id=...`, `useSearchParams()` inside `<Suspense>`).
10. **Frontend tests.** Added component tests under
    `src/components/polestar/` and `src/lib/polestar/api.test.ts`; all API
    calls are mocked.
11. **Docs.** Added this plan and the design copy under
    `docs/superpowers/`.

## Verification

Backend:

```sh
cd apps/orchestrator
PYTHONPATH=$PWD .venv/bin/python -m pytest -q \
  tests/test_polestar_repo.py tests/test_polestar_api.py \
  tests/test_polestar_tools.py tests/test_polestar_prompt.py
# 41 passed
```

Full backend suite: `1090 passed, 1 skipped`.

Frontend:

```sh
npx vitest run src/components/polestar src/lib/polestar   # 32 passed
npx tsc --noEmit                                          # clean
npx vitest run                                            # 773 passed
npx next build --webpack                                  # static export OK
```

`npm run build` (Turbopack default) cannot resolve the shared `node_modules`
symlink from this worktree; the webpack build emits the same static export.
The main worktree/controller build is not affected by the feature code.

## Integration notes

- Navigation to `/polestar` is intentionally not wired into `src/app/page.tsx`
  or `ChatUI.tsx`; the controller adds the entry point.
- `note_id` and the "Related notes" slot are ready for the Notes integration
  (`anchor_type='goal'`); v1 renders nothing there.
- The weekly review job (v1.1) can build on `GET /v1/polestar/summary`.
