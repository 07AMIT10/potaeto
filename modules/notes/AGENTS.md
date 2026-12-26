# Notes — Agent Guide

## Read order

1. Root `AGENTS.md`.
2. `docs/ARCHITECTURE.md` and `docs/PATTERNS.md`.
3. `modules/notes/README.md`, then `DESIGN.md` and `PATTERNS.md`.
4. Code: `apps/orchestrator/app/modules/notes/` (`api.py`, `repo.py`,
   `tools.py`), `src/modules/notes/lib/api.ts`, `src/modules/notes/lib/types.ts`,
   `src/modules/notes/components/`.

## Owned paths

- Backend: `apps/orchestrator/app/modules/notes/`
- Backend tests: `apps/orchestrator/tests/test_notes_*.py`
- Frontend: `src/modules/notes/`, `src/app/notes/`
- Public frontend entry: `src/modules/notes/index.ts`
- Docs: `modules/notes/` (`module.toml` and the four docs plus `docs/`)

## Declared dependencies

From `modules/notes/module.toml`:

```toml
depends_on = []
frontend_depends_on = []
```

No backend or frontend module dependencies. Other modules depend on Notes
(`wearables` backend, `polestar` frontend); keep the public roots
(`app.modules.notes.__all__` and `src/modules/notes/index.ts`) stable when
changing internals.

## Common tasks

- **Add or change an API field:** update `NoteCreate`/`NotePatch` and
  `NoteResponse` in `api.py`, validation/caps in `repo.py`, normalization and
  types in `src/modules/notes/lib/{api,types}.ts`, tests on both sides, and
  this module's README/DESIGN tables.
- **Add an agent tool:** add the method to `NoteTools`, include its name in
  `as_tool_map()`, return the `{"ok": ...}` envelope, add a test in
  `tests/test_notes_tools.py`. If the tool changes model behavior, update
  `NOTES_INSTRUCTION` in the kernel only with the kernel owner's coordination.
- **Add a migration:** the module has no `migrations/` directory yet; create
  `apps/orchestrator/app/modules/notes/migrations/NNNN_description.sql` with an
  additive, idempotent statement. Never edit baseline `0015_notes.sql`.
- **Touch UI search/filters:** keep the 250 ms debounce in `NotesShell`, use
  `NotesApi.list` filters, and add component tests in
  `components/notes.test.tsx`.

## What not to touch

- Do not add notes routes, tools, or nav entries in `app/main.py`,
  `app/agent/factory.py`, `src/app/page.tsx`, or `src/app/layout.tsx`.
- Do not import `app.modules.notes.repo` or `src/modules/notes/lib/*` from
  another module; use the public roots.
- Do not change the `notes` table or prompt text from another module's owned
  files. Do not add cross-module foreign keys to `notes`.
- Do not log note text or introduce id-only repo lookups.
- Do not edit generated catalog files by hand.

## Commands and definition of done

```bash
python3 scripts/modules.py test notes
(cd apps/orchestrator && uv run --extra dev pytest -q tests/test_notes_*.py)
npx vitest run src/modules/notes
npx tsc --noEmit
python3 scripts/check_boundaries.py
python3 scripts/modules.py check
bash scripts/check-pii.sh
```

Done means: backend and frontend module tests pass, typecheck is clean,
manifests/generated docs are unchanged unless `module.toml` changed, boundary
and PII checks pass, and README/DESIGN/PATTERNS reflect any changed behavior or
API. For docs-only changes, skip code tests and formatters.
