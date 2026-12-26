# Adding or Extending a Module

This guide is the checklist for creating a new feature module or adding a
surface to an existing one. The system is designed so routine work never
requires editing a central router list, tool factory, nav array, or migration
counter.

## 1. Pick the module id and declare dependencies

1. Copy `docs/templates/module/` to `modules/<id>/` (or create the files
   manually). Replace the example id and fill every required doc. The id is lowercase snake_case and must match the backend
   package directory `apps/orchestrator/app/modules/<id>/`.
2. Edit `modules/<id>/module.toml`:
   * top-level metadata (`title`, `summary`, `status`, `order`);
   * `depends_on` — backend modules whose public API you import;
   * `frontend_depends_on` — modules whose frontend `index.ts` you import;
   * `[paths]` — owned backend/frontend/native/deploy/test/doc paths (globs
     allowed for tests);
   * `[ui]` (if it has a page): icon, href, tile/nav placement, overlays.
3. Write the four required docs at creation time: `README.md`, `DESIGN.md`,
   `PATTERNS.md`, `AGENTS.md` (linked from the module catalog).

## 2. Backend slice (`apps/orchestrator/app/modules/<id>/`)

1. `__init__.py` — the public API. Import only stable symbols and list them in
   `__all__`. Other modules and the kernel may import only this root.
2. `module.py` — the descriptor:

```python
from app.module_system import ModuleAppContext, ModuleToolContext, PotaetoModule
from app.modules.example.api import router

def _tools(ctx: ModuleToolContext):
    return ExampleTools(ctx.db).as_tool_map()

MODULE = PotaetoModule(
    id="example", title="Example", summary="...", order=75,
    depends_on=("memory",),
    routers=(router,),
    tools=_tools,
)
```

3. `api.py` — an `APIRouter` with its own prefix/tags; auth via
   `require_device`/`AuthContext` and scope every query by `user_id`.
4. `repo.py` — repository for the tables this module owns.
5. `tools.py` — agent tools; read `ctx` flags to keep archive reads
   interactive-only and expose job-only tools only when the matching flag is
   set.
6. `runtime.py` — optional `configure(app, ctx)`, `startup(app)`,
   `shutdown(app)` hooks; store resources under `app.state` (use module-prefixed
   attribute names) and clean up tasks in reverse.
7. `migrations/NNNN_description.sql` — new schema, tracked per module in
   `module_migrations`. Do not reuse a version inside the module. Migrations
   run in alphabetical module order, so keep each migration self-contained
   (no references to another module's tables/columns, no cross-module FKs).

`app/main.py` and `app/agent/factory.py` do not change. Module-specific prompt
guidance is the current exception: it lives in `app/agent/prompts.py` (keyed by
tool name), so coordinate there instead of importing module internals.

## 3. Frontend slice (`src/modules/<id>/`)

1. Put domain types/lib in `src/modules/<id>/lib/`, components in
   `src/modules/<id>/components/`, and module-specific native bridges in
   `src/modules/<id>/native/`.
2. If another module will import from this module, export the supported
   surface from `src/modules/<id>/index.ts` and list that file under
   `paths.frontend_public` in the manifest; consumers declare
   `frontend_depends_on`.
3. Keep Next.js route files thin under `src/app/<route>/page.tsx`; claim the
   route folder in `paths.frontend`.
4. Add the module to `module.toml`'s `[ui]` to show up on home/nav, and list
   any global overlay component under `ui.overlays` (named export + `from`
   alias + `key`).
5. Run `python3 scripts/modules.py generate` to refresh:
   * `src/lib/modules/catalog.generated.ts`
   * `src/components/modules/ModuleOverlays.generated.tsx`
   * `docs/MODULES.md`

Never edit generated files by hand.

## 4. Native / device / deploy surfaces

* Tauri plugins live in `src-tauri/plugins/tauri-plugin-<name>/` and are added
  to `src-tauri/Cargo.toml` + `src-tauri/src/lib.rs` (this is the shell
  composition for native plugins; keep it minimal and capability-scoped).
* Wear OS code lives under `apps/wear/` (wearables module).
* Firmware lives under `firmware/` (hardware module).
* Module systemd units belong in `deploy/` and should be listed in the
  manifest's `paths.deploy`.

## 5. Tests and CI

* Backend tests live in `apps/orchestrator/tests/test_<id>_*.py`; list the
  glob(s) in `paths.backend_tests`. Validation requires each glob to match at
  least one real `test_*.py` file under `apps/orchestrator`, the backend
  package to contain `__init__.py` + `module.py`, and all four module docs to
  be filled in (placeholders fail `scripts/modules.py check`).
* Frontend tests are co-located (`*.test.ts(x)`) under the module's frontend
  paths and run automatically by `modules.py test <id> --frontend`.
* Add/extend module-system tests when adding new descriptor capabilities or
  migration behavior (`tests/test_module_system.py`).
* Run locally:

```bash
python3 scripts/modules.py check
python3 scripts/check_boundaries.py
python3 scripts/modules.py test <id>
(cd apps/orchestrator && uv run --extra dev pytest -q)
npx tsc --noEmit && npm test
bash scripts/check-pii.sh
```

* In the PR description: list module id(s), surfaces touched, dependency edges
  added, migration versions, and validation output. Never include sensitive
  host/user/device details; use placeholders.

## 6. Removing or extracting a module

1. Remove the directory under `app/modules/<id>/` and `src/modules/<id>/` plus
   owned routes/native paths listed in the manifest.
2. Remove `modules/<id>/`, then run `python3 scripts/modules.py generate`.
3. Delete or repurpose its tests; leave baseline migrations untouched and add
   a module migration if tables must be dropped (prefer keeping data).
4. `scripts/modules.py check` and `check_boundaries.py` will point out any
   remaining references.

**Database note:** removing the code does not remove the module's tables or
its rows in `module_migrations`. If the module is later re-added, continue its
migration version sequence after the highest applied version (do not reuse
`0001`); if data must be dropped, ship an explicit additive module migration
to drop/clean it first rather than expecting re-creation to rerun `0001`.
