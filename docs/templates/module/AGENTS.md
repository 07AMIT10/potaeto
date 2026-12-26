# <Module Title> — Agent Guide

## Read order

1. This file, then `modules/<id>/README.md`, `DESIGN.md`, `PATTERNS.md`.
2. `modules/<id>/module.toml` for owned paths, dependencies, UI metadata, and
   test globs; `modules/<id>/docs/` for dated designs/runbooks.
3. Owned code under `apps/orchestrator/app/modules/<id>/` and
   `src/modules/<id>/` (plus routes/native paths listed in the manifest).
4. Repository docs as needed: `docs/ARCHITECTURE.md`, `docs/PATTERNS.md`,
   `docs/MODULE_GUIDE.md`.

## Ownership and dependencies

- Owned paths: `<copy from module.toml paths>`.
- Declared backend deps (`depends_on`): `<ids>` — import only via
  `from app.modules.<dep> import <public symbol>` (listed in its `__all__`).
- Declared frontend deps (`frontend_depends_on`): `<ids>` — import only through
  the dependency's `frontend_public` barrel (normally `index.ts`).
- Do not edit other modules' code, `app/main.py`, `agent/factory.py`,
  `agent/prompts.py` (shared prompt text), or generated files
  (`catalog.generated.ts`, `ModuleOverlays.generated.tsx`, `docs/MODULES.md`).

## Common tasks

- **Endpoint/API:** edit `api.py`, add repository/service methods, update the
  frontend client/types if present, and add tests.
- **Schema:** add `apps/orchestrator/app/modules/<id>/migrations/NNNN_*.sql`
  (additive; never edit applied migrations or baseline `0001`–`0034`).
- **Agent tools:** implement in `tools.py` and contribute through
  `MODULE.tools(ctx)`; respect opt-in flags and the silent-archive rule for
  private archives.
- **Background work:** put configure/startup/shutdown in `runtime.py`; cancel
  and await tasks before the shared DB closes.
- **UI:** edit `src/modules/<id>/`, keep routes thin under `src/app/`, and
  update `module.toml` `[ui]` + run `python3 scripts/modules.py generate` for
  tiles/nav/overlays.

## Commands

```bash
python3 scripts/modules.py test <id>
(cd apps/orchestrator && uv run --extra dev pytest tests/test_<id>_*.py -q)
npx vitest run src/modules/<id>            # if frontend exists
python3 scripts/modules.py check
python3 scripts/check_boundaries.py
bash scripts/check-pii.sh
```

Run module-scoped tests and static checks; run the full suites only when your
change crosses shared kernel/platform code.

## Definition of done

- Behavior implemented and covered by focused backend/frontend tests.
- `python3 scripts/modules.py check` and `python3 scripts/check_boundaries.py`
  pass.
- Module docs (`README.md`, `DESIGN.md`, `PATTERNS.md`) updated for behavior,
  API, schema, flags, or dependencies; manifest paths accurate.
- No personal data/PII, secrets, hostnames, or device identifiers committed;
  `bash scripts/check-pii.sh` passes.
