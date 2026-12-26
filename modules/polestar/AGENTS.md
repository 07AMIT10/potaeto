# Polestar — Agent Guide

## Read order

1. Root `AGENTS.md`.
2. `docs/ARCHITECTURE.md` and `docs/PATTERNS.md`.
3. `modules/polestar/README.md`, then `DESIGN.md` and `PATTERNS.md`.
4. Code: `apps/orchestrator/app/modules/polestar/` (`api.py`, `repo.py`,
   `tools.py`), `src/modules/polestar/lib/` and `components/`, and the routes
   under `src/app/polestar/`.

## Owned paths

- Backend: `apps/orchestrator/app/modules/polestar/`
- Backend tests: `apps/orchestrator/tests/test_polestar_*.py`
- Frontend: `src/modules/polestar/`, `src/app/polestar/`
- Docs: `modules/polestar/` (`module.toml` and the four docs plus `docs/`)

## Declared dependencies

From `modules/polestar/module.toml`:

```toml
depends_on = []
frontend_depends_on = ["notes"]
```

- Backend: no module dependencies; uses kernel auth, DB, prompts, and module
  system.
- Frontend: imports `NotesApi` and `Note` only from `@/modules/notes`
  (`src/modules/notes/index.ts`) for read-only related notes.

## Common tasks

- **Change a goal field:** update request/response models in `api.py`, repo
  validation/caps in `repo.py`, TS types + `normalizeGoal` in
  `src/modules/polestar/lib/{types,api}.ts`, UI components, and tests.
- **Add an API endpoint:** add the route in `api.py` (device-auth via
  `require_device`, user-scoped via the repos), Pydantic models, tests in
  `test_polestar_api.py`, and frontend methods if the UI needs it.
- **Add or change a tool:** add the method to `PolestarTools`, include it in
  `as_tool_map()`, return the `{"ok": ...}` envelope with capped text, and add
  a test in `test_polestar_tools.py`. Prompt guidance lives in kernel
  `app/agent/prompts.py` (`POLESTAR_INSTRUCTION`) and changes require kernel
  coordination.
- **Add a migration:** create
  `apps/orchestrator/app/modules/polestar/migrations/NNNN_description.sql`
  (additive, idempotent); never edit baseline `0016_polestar.sql`.
- **Touch goal detail notes:** keep `RelatedNotes` read-only and use only the
  public Notes barrel. Update tests in `RelatedNotes.test.tsx` and
  `src/app/polestar/` route behavior as needed.

## What not to touch

- Do not register routes or tools in `app/main.py`, `app/agent/factory.py`,
  `src/app/page.tsx`, or `src/app/layout.tsx`.
- Do not import `app.modules.polestar.repo` or `src/modules/polestar/lib/*`
  from other modules.
- Do not write notes from Polestar or reach into `src/modules/notes/lib/*`.
- Do not log titles, reasons, progress notes, or tokens; do not add id-only
  repository methods.
- Do not add reminder/notification workers here without a design change; none
  exist today.

## Commands and definition of done

```bash
python3 scripts/modules.py test polestar
(cd apps/orchestrator && uv run --extra dev pytest -q tests/test_polestar_*.py)
npx vitest run src/modules/polestar
npx tsc --noEmit
python3 scripts/check_boundaries.py
python3 scripts/modules.py check
bash scripts/check-pii.sh
```

Done means: backend and frontend module tests pass, typecheck is clean,
boundary/module/PII checks pass, no generated-file drift unless `module.toml`
changed, and README/DESIGN/PATTERNS match any changed behavior or API. For
docs-only changes, skip code tests and formatters.
