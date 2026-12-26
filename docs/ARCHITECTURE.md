# Potaeto Architecture

This document is the contract for how code is organized and how modules may
depend on each other. It is enforced by `scripts/check_boundaries.py`,
`scripts/modules.py check`, and the test suites in CI.

## 1. Goals and principles

Potaeto is a **modular monolith**. The product benefits from one process, one
SQLite core, one PWA bundle, and one-command local hosting, so modules are not
separate services. Instead, boundaries are drawn so teams and agents can change
one capability without coordinating with another:

1. **One capability, one module.** A module owns everything needed for that
   capability across the stacks it touches (backend, frontend, native, deploy,
   docs). Examples: `journal`, `wearables`, `movement`, `library`, `papers`.
2. **Thin composition roots.** `app/main.py`, `src/app/page.tsx`, and
   `src/app/layout.tsx` compose modules; they do not name features or contain
   feature logic.
3. **Declared, acyclic dependencies.** A module declares the modules it
   consumes and may use only their public API. Everything else is a kernel or
   platform service.
4. **Conflict-free ownership.** Each module has its own manifest, docs,
   migration sequence, tests, and (where applicable) frontend slice and native
   plugin. Adding a migration or a route does not edit a shared list.
5. **Agent-readable by construction.** Every module has `README.md`,
   `DESIGN.md`, `PATTERNS.md`, and `AGENTS.md`; generated catalogs keep the
   human/agent index from drifting.
6. **Safety is structural.** Public-repo privacy rules, PII scanning, tool
   approval gating, read-mostly device auth, and boundary checks are part of
   the normal build, not optional discipline.

Non-goals: independent deployability per module, cross-language workspace
package managers, and micro-frontends. The module contract is designed so a
module can later be extracted into a package or service without changing its
dependents' source (they already talk to a public entrypoint).

## 2. Layers and dependency direction

### Backend (`apps/orchestrator/app/`)

```
                 app/main.py + app/cli.py        (composition roots)
                           |
        +------------------+-------------------+
        v                                      v
  kernel packages (app/*)              app/modules/<id>/   (feature slices)
  agent, providers, auth, db,                 |
  scheduler, tools, workflows,                | may import kernel freely
  security, telegram, ...                     | and declared deps' public roots
        |                                      |
        +----------- SQLite stores ------------+
```

* **Kernel** — agent runtime (`agent/`), model providers/catalog/router/skills
  (`providers/`, `catalog/`, `router/`, `skills/`), SQLite kernel (`db/`),
  scheduler/jobs/workflows/tasks (`scheduler/`, `workflows/`, `agent/tasks.py`,
  `agent/swarm.py`), auth/sync/security (`auth/`, `security/`), core API routes
  (`api/`), Telegram (`telegram/`), and shared tools registry (`tools/`).
* **Modules** — every package under `app/modules/<id>/`. A module may import
  kernel packages freely, its own code freely, and another module **only** via
  `from app.modules.<dep> import Name`, where `<dep>` is listed in the module's
  `depends_on` and `Name` is in `<dep>/__init__.py`'s `__all__`.
* **Kernel consuming a module** — allowed only through the same public root
  (`from app.modules.<id> import Name`). Deep imports (`app.modules.<id>.foo`)
  are a boundary violation. This keeps module internals free to refactor.
* `app/main.py` is the only file that receives discovered modules to mount
  routers and run lifecycle hooks; it never imports a module by name.

### Frontend (`src/`)

```
        shell (composition root)
        src/app/** routes not owned by a module, chat/tasks UI, avatar UI
                 |  may import platform, shell, and modules
                 v
        feature modules (src/modules/<id>/ + owned routes under src/app/)
                 |  may import platform + own slice + declared frontend deps
                 |  through their frontend_public entry (index.ts)
                 v
        platform (src/lib/{core,auth,storage,platform,perf,native,...},
                  src/components/{providers,storage,sync}, ...)
                    may import platform only (+ external packages)
```

* **Platform** is enumerated in [`architecture.toml`](../architecture.toml).
  Platform code knows nothing about feature modules.
* **Shell** is the default for any `src/` file not claimed by a module or
  platform: app routes for chat/onboarding/pairing, chat and task workspace UI,
  the home page, the root layout. Shell composes modules.
* **Modules** live under `src/modules/<id>/`; their Next.js route entries stay
  under `src/app/<route>/` (Next requires routes there) and are claimed by the
  module manifest. A module may import another module only if it is listed in
  `frontend_depends_on`, and only through a barrel listed in the dependency's
  `frontend_public`.
* **Generated composition** (`scripts/modules.py generate`):
  * `src/lib/modules/catalog.generated.ts` — home tiles/navigation metadata.
  * `src/components/modules/ModuleOverlays.generated.tsx` — global overlays
    (e.g. journal deep-link handler, player navigation bridge).
  * `docs/MODULES.md` — the catalog table and dependency graph.

### Native, device, and deploy surfaces

A manifest's `[paths]` maps each module's `backend`, `frontend`, `native`,
`deploy`, and `docs` paths:

* Tauri plugins live in `src-tauri/plugins/tauri-plugin-<name>/` (journal,
  movement, audiobook) and are also Rust workspace path dependencies in
  `src-tauri/Cargo.toml`.
* The Wear OS app lives in `apps/wear/` (owned by `wearables`).
* Arduino sketches live in `firmware/` (owned by `hardware`).
* Systemd units/Caddy config live in `deploy/`; module-specific units are
  listed under the module's `paths.deploy`.

## 3. Module anatomy

Backend (`apps/orchestrator/app/modules/<id>/`):

```
__init__.py      public API only (explicit __all__; imported by other modules/kernel)
module.py        PotaetoModule descriptor (routers, tools, middleware, lifecycle hooks)
api*.py          FastAPI routers (mounted automatically; prefix/tags owned here)
tools*.py        agent tools contributed via MODULE.tools(ctx)
repo*.py         SQLite repositories for tables owned by this module
<domain>.py      services/engines/pipelines (package-private implementation)
runtime.py       configure/startup/shutdown helpers, background loops
middleware.py    optional ASGI middleware (e.g. wearables JSON body cap)
migrations/      optional module migrations: NNNN_description.sql
```

Frontend (`src/modules/<id>/`):

```
lib/             API clients, domain types, pure helpers (+ co-located tests)
components/      React UI for this module
native/          module-specific Tauri bridge wrappers (journal/movement/library)
audio/           library playback engines (library module)
index.ts         public frontend entry for other modules (when depended on)
```

Catalog (`modules/<id>/`):

```
module.toml      manifest: metadata, deps, UI, owned paths, tests, public entries
README.md        what it is, surfaces/API, ownership, commands, docs index
DESIGN.md        architecture/behavior contract, data model, invariants
PATTERNS.md      implementation patterns and pitfalls specific to this module
AGENTS.md        how an agent should work in this module (read order, checks)
docs/            dated design specs, runbooks, historical plans for this module
```

## 4. Discovery and lifecycle

`app/module_system.py`:

1. `discover_modules()` scans `app/modules` with `pkgutil`, imports each
   `app.modules.<id>.module`, and reads its `MODULE: PotaetoModule` descriptor.
   `id` must equal the directory name; unknown dependencies and cycles fail
   loudly with `ModuleSystemError`.
2. Modules are topologically ordered dependencies-first; `order` then `id`
   break ties. Discovery is cached per process.
3. `create_app()` attaches core state, then for each module calls
   `module.configure(app, ModuleAppContext(settings, db))`, registers
   `module.asgi_middlewares` (before CORS), then mounts core routers and
   `module.resolved_routers()`.
4. On lifespan entry the kernel resolves the active model and builds the
   `TaskEngine` (tool registry includes every module's contributed tools).
   Then `module.startup(app)` runs in dependency order (e.g. telemetry writer
   starts before hardware bridges; job seeding happens before the job runner).
   Then kernel loops start (job runner, task poller, Telegram bot).
5. On shutdown, kernel tasks stop first, then `module.shutdown(app)` runs in
   reverse dependency order, then the DB closes.

A module's descriptor is the only place it registers wiring:

```python
MODULE = PotaetoModule(
    id="journal", title="Self Journal", order=40,
    depends_on=("library", "memory"),
    routers=(router,),
    tools=journal_tools,          # callable receiving ModuleToolContext
    startup=runtime.startup,
)
```

## 5. Agent tools and safety doctrine

`build_tool_registry()` in `app/agent/factory.py` starts with kernel tools
(host monitor, Lens research, sandboxed `run_command`) and merges every
module's `MODULE.tools(ctx)` contribution. It rejects duplicate tool names and
applies the profile allowlist last.

`ModuleToolContext` carries the current opt-in flags (`include_movement`,
`include_wearables`, `include_wearables_jobs`, `include_journal_jobs`,
`include_paper_jobs`, telemetry paths, shared `paper_service`, `task_engine`).
Modules decide from those flags. This preserves the **silent-archive doctrine**:
movement and wearables read tools are advertised only to interactive chat/
Telegram turns, never to background jobs; job-only internal tools are exposed
only through `*_jobs` flags. Approval gating remains in `ToolRegistry`.

## 6. Data ownership and migrations

* **Core DB** (`data/potaeto.db`) is opened once as a `LockedConnection`
  (WAL, `synchronous=FULL`, `foreign_keys=ON`) with a process-wide reentrant
  write lock. Repositories live with the module that owns the tables.
* **Baseline schema** `0001`–`0034` is frozen history in
  `app/db/migrations/`, tracked by integer version in `schema_version`.
* **Module schema** changes go in `app/modules/<id>/migrations/NNNN_*.sql`,
  tracked per module `(module, version)` in `module_migrations`. Each module
  owns an independent version sequence; collisions between modules are
  impossible. Migrations are applied atomically with their ledger row and
  re-running is a no-op. Never edit an applied migration; add a new one.
  Module migrations are applied in alphabetical module order, so **each module
  migration must be self-contained**: never reference tables/columns created by
  another module's migration and never add cross-module foreign keys. If a
  module needs another module's data, store its ID as a plain value and use
  that module's public service/contract.
* **Sidecar DBs** (`telemetry.db`, `host.db`, `papers.db`) are owned by their
  modules (`telemetry` exposes the stores; `papers` owns its sidecar tree).
  History readers use read-only connections so they cannot block writers or
  mutate stores.
* **Module data ownership rule:** a module's repository is the only code that
  writes its tables. Other modules consume public service functions instead of
  issuing SQL against another module's tables.
* **Known, deliberate boundary exceptions (do not copy as precedent):**
  * `journal/repo.py` retracts journal-derived `memories` rows directly inside
    the delete transaction to preserve delete-vs-pipeline race guarantees
    (mirror of `MemoryService.retract`); it avoids a cross-service transaction.
  * `papers/personal_context.py` reads `journal_entries.summary_json` when the
    optional journal-personalization toggle is on; it guards table existence
    rather than importing journal code.
  * Kernel `db/connection.py` backfills `vec_memories` from `memories` during
    migrations (the memory module's vector index is part of the core schema
    upgrade path).
  * `agent/context.py`, `agent/loop.py`, and `workflows/steps.py` consume
    public module APIs for memory/patterns/wearables/journal/voice as the
    kernel's contract-facing reads.
  * Hardware LED/robot/status/live-alert routes are local-network oriented and
    do not all declare `require_device` (see `modules/hardware/DESIGN.md`);
    keep the core on a trusted network or front it with an authenticated
    reverse proxy until they are hardened.
  * Module-specific prompt text lives in `app/agent/prompts.py` keyed by tool
    name; this is shared prompt assembly to coordinate when adding prompt
    guidance.

## 7. Frontend composition contract

* Routes: Next.js requires `src/app/**/page.tsx`/`layout.tsx`. Module routes
  remain thin entries that import module components/libs; the manifest claims
  those route folders so boundary checks treat them as module code.
* Cross-module UI imports use the dependency's `index.ts` barrel listed in
  `frontend_public`. Platform contracts shared by everyone (wire cards, core
  types) live in `src/lib/core/types.ts`.
* Home navigation/tiles and global overlays are derived from `module.toml`
  (`[ui]`) by `scripts/modules.py generate`; never hand-edit the generated
  files. Adding a tile/nav item/overlay is a manifest + component change.
* Styling and PWA conventions (static export, same-origin `/v1/*`, IndexedDB
  offline cache, provider hierarchy) are documented in `docs/PATTERNS.md`.

## 8. Enforcement and CI

| Check | Command | What it guarantees |
|---|---|---|
| Catalog manifest/descriptor parity | `python3 scripts/modules.py check` | paths exist, docs exist, descriptor `order`/`depends_on` match, generated files up to date |
| Boundary rules | `python3 scripts/check_boundaries.py` | backend import rules, frontend platform/shell/module rules, public API usage |
| Module unit tests | `python3 scripts/modules.py test <id>` | module-scoped backend + frontend tests |
| Full backend suite | `cd apps/orchestrator && uv run --extra dev pytest -q` | behavior + module-system and migration tests |
| Frontend checks | `npx tsc --noEmit && npm test && npm run build` | types, UI behavior, static export |
| PII/secret screen | `bash scripts/check-pii.sh` | public-repo safety |

CI runs catalog/boundary checks, PII scan, backend tests, frontend tests/build,
and the MCP test workflow. See `.github/workflows/`.

## 9. Evolution path

The module contract is deliberately stricter than a folder convention and
looser than service isolation:

* A module can be extracted into a separate package/service later by moving
  its slice and replacing its public `__init__.py` with a client adapter; its
  dependents already import only that surface.
* New surfaces (e.g. a CLI or worker) plug into the same descriptor/manifest.
* If a module grows its own database, it already owns a migration namespace;
  only repository access changes.
* If two modules need to communicate without a code dependency, add an event
  contract in the kernel rather than importing internals.

The rules that make independent work possible are enumerated in
[`PATTERNS.md`](PATTERNS.md); the step-by-step recipe for new modules is in
[`MODULE_GUIDE.md`](MODULE_GUIDE.md).
